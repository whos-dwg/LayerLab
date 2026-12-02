/* Run after installing jsdom@26.1.0 into temp/layerlab-dom-tests. No live browser or CAD writes. */
'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {webcrypto}=require('node:crypto');
const {JSDOM,VirtualConsole}=require(process.env.LAYERLAB_JSDOM_MODULE||'../temp/layerlab-dom-tests/node_modules/jsdom');
const root=path.resolve(__dirname,'..'),ui=path.join(root,'src/dwg-layer-standardizer/ui');
// Entirely synthetic fixtures; no imported company standard is read or reproduced.
const actualStandard={schema:'cad-layer-standard/v1',name:'Synthetic UI Fixture',version:'0.0.1',layers:[
  {name:'TEST-DOOR',aci:7,linetype:'Continuous',lineweight:-3,category:'door'},
  {name:'TEST-PLANT',aci:3,linetype:'Continuous',lineweight:9,category:'furniture'},
  {name:'TEST-FURN',aci:4,linetype:'HIDDEN',lineweight:18,category:'furniture'},
  ...Array.from({length:44},(_,i)=>({name:'TEST-TARGET-'+String(i).padStart(3,'0'),aci:7,linetype:'Continuous',lineweight:25,category:'fixture'}))
]};
const JOB='f83689bd-a231-4a4a-b601-329990d9ee09';
const inventory={schema:'cad-layer-inventory/v1',job_id:JOB,filename:'review-fixture.dxf',filetype:'DXF',can_convert:true,sha256:'fixture-original-source',total_entities:70,warnings:[],
  layers:Array.from({length:71},(_,i)=>({name:i===0?'0':i===70?'UNKNOWN':i===1?'A-DOOR':'SOURCE-'+String(i).padStart(3,'0'),protected:i===0,protected_reason:i===0?'system layer':null,
    total:i===0?0:1,types:i===0?{}:{LINE:1},block_names:{},counts:{model:1,paper:0,block:0},color:{aci:7},linetype:'CONTINUOUS',lineweight:-3,
    preview:i===0?[]:[{kind:'line',points:[[i,0],[i+1,10]]}]}))};
const suggestions=inventory.layers.filter(r=>!r.protected).map(r=>({source:r.name,target:r.name==='UNKNOWN'?null:'TEST-DOOR',reason:'Fixture evidence for '+r.name}));
const copy=value=>JSON.parse(JSON.stringify(value));
async function until(check,message='condition',timeout=2500) {
  const deadline=Date.now()+timeout;
  while(!check()){if(Date.now()>deadline)throw Error('Timed out: '+message);await new Promise(r=>setTimeout(r,15));}
}
async function boot(options={}) {
  const errors=[],calls=[],virtualConsole=new VirtualConsole();
  virtualConsole.on('jsdomError',e=>errors.push(e.message));
  const dom=new JSDOM(fs.readFileSync(path.join(ui,'index.html'),'utf8'),{url:'http://127.0.0.1:8765/',runScripts:'outside-only',pretendToBeVisual:true,virtualConsole});
  const w=dom.window,standard=copy(options.standard||actualStandard);
  Object.defineProperty(w,'crypto',{value:webcrypto});w.TextEncoder=TextEncoder;
  w.CSS={escape:s=>String(s).replace(/["\\]/g,'\\$&')};
  w.matchMedia=()=>({matches:true,addEventListener(){},removeEventListener(){}});
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new w.Event('close'));};
  if(options.savePicker)w.showSaveFilePicker=options.savePicker;
  if(options.onBackup) {
    let backup;
    w.Blob=Blob;
    w.URL.createObjectURL=blob=>{backup=blob;return 'blob:review-fixture';};
    w.URL.revokeObjectURL=()=>{};
    w.HTMLAnchorElement.prototype.click=function(){options.onBackup(this.download,backup);};
  }
  if(options.onDownload) {
    w.HTMLAnchorElement.prototype.click=function(){options.onDownload(this.getAttribute('href'),this.download);};
  }
  if(options.storage)for(const [key,value]of Object.entries(options.storage))w.localStorage.setItem(key,value);
  if(options.storageFailure)w.Storage.prototype.setItem=function(){throw new w.DOMException('Storage quota exceeded','QuotaExceededError');};
  let conversions=0,statusReads=0;
  w.fetch=async(url,init={})=>{
    calls.push([url,init.method||'GET']);let value;
    if(url==='/api/health')value={version:'test',semantic_suggest:options.semantic||{available:false}};
    else if(url==='/api/standard')value=standard;
    else if(url==='/api/jobs/'+JOB+'/suggest'){
      const body=JSON.parse(init.body);
      assert.deepEqual(Object.keys(body),['standard']);
      value={standard:options.normalizedStandard||body.standard,suggestions:options.rescoredSuggestions||suggestions};
    }
    else if(url==='/api/demo')value={inventory:options.demoInventory||inventory,standard,suggestions};
    else if(url==='/api/jobs/'+JOB+'/inventory'||url==='/api/jobs/'+JOB+'/files/inventory.json'){
      if(options.expiredJob)throw Error('Missing job');
      value=options.serverInventory||inventory;
      if(url.endsWith('/inventory')){
        value={...value};
        delete value.objects;
      }
    } else if(url.startsWith('/api/jobs/'+JOB+'/convert?run_id=')&&options.convertResult){
      const runId=new URL(url,w.location.href).searchParams.get('run_id');
      const failure=options.conversionErrors?.[conversions++];
      if(failure==='http')return {ok:false,status:422,json:async()=>({detail:'Second conversion rejected'})};
      if(failure==='network')throw new TypeError('Connection lost');
      value={...options.convertResult,run_id:runId};
    } else if(url.startsWith('/api/jobs/'+JOB+'/runs/')&&options.recoverResult){
      const runId=url.split('/').at(-1);
      const result={...options.convertResult,run_id:runId};
      if(options.recoverResult==='current'&&statusReads<2) {
        if(statusReads++===0)throw new TypeError('Transient status lookup');
        value={run_id:runId,status:'running'};
      }
      else if(options.recoverResult==='failed')value={run_id:runId,status:'failed',detail:'Native validation failed'};
      else value={run_id:options.recoverResult==='old'?JOB:runId,status:'verified',result};
    } else if(url==='/api/jobs/'+JOB+'/dws'&&options.dwsResult)value=await options.dwsResult;
    else if(url==='/api/jobs/'+JOB+'/plan'&&options.planResult)value=options.planResult;
    else if(url==='/api/jobs/'+JOB+'/semantic-suggest'&&options.semantic) {
      options.onModelRequest?.(JSON.parse(init.body));
      value=options.modelResult||{engine:'semantic-model',suggestions};
    }
    else if(url==='/api/workspace/cleanup'&&options.cleanupJobs) {
      if(init.method==='POST')value=options.onCleanup(JSON.parse(init.body));
      else value={retention_days:30,jobs:options.cleanupJobs};
    }
    else if(String(url).startsWith('/downloads/'))value={};
    else throw Error('Unexpected API request: '+url);
    return {ok:true,json:async()=>copy(value),blob:async()=>new w.Blob(['fixture'])};
  };
  for(const file of ['workbench-core.js','preview-hover.js','app.js'])w.eval(fs.readFileSync(path.join(ui,file),'utf8'));
  await until(()=>!w.document.querySelector('#demo-btn').disabled,'initialize');
  const $=selector=>w.document.querySelector(selector);
  return {w,dom,$,calls,errors,storage:()=>Object.fromEntries(Array.from({length:w.localStorage.length},(_,i)=>{const k=w.localStorage.key(i);return [k,w.localStorage.getItem(k)];})),
    load:async()=>{$('#demo-btn').click();await until(()=>$('#stat-layers').textContent==='71','demo import');},
    settle:async()=>until(()=>$('#review-save-status').textContent.includes('草稿已保存'),'autosave'),close:()=>dom.window.close()};
}
function clickTarget(p,name){p.$('[data-target="'+name+'"]').click();}
function currentSource(p,name){p.$('[data-source="'+name+'"] .source-button').click();}
async function saveFixtureReview(p) {
  await p.load();
  const last=actualStandard.layers.at(-1).name;
  clickTarget(p,last);p.$('#select-all').click();p.$('#next-page').click();p.$('#select-all').click();
  assert.equal(p.$('#selected-count').textContent,'59');
  assert.match(p.$('#hidden-selected').textContent,/29/);
  assert.equal(p.$('#bulk-row').hidden,false);assert.equal(p.$('#current-actions').hidden,true);
  p.$('#bulk-stage').click();p.$('#bulk-approve').click();
  assert.equal(p.$('#stat-approved').textContent,'59');assert.equal(p.$('#bulk-row').hidden,true);
  p.$('#next-page').click();currentSource(p,'UNKNOWN');clickTarget(p,'TEST-DOOR');p.$('#current-stage').click();
  assert.match(p.$('#current-target').textContent,/暫定映射/);
  await p.settle();
}

test('all 47 synthetic targets are rendered without pagination or implicit first target',async()=>{
  const p=await boot();try {
    assert.equal(p.w.document.querySelectorAll('[data-target]').length,47);
    assert.equal(p.$('#target-next'),null);assert.match(p.$('#target-count').textContent,/全部 47/);
    assert.equal(p.w.document.querySelector('[data-target][aria-pressed="true"]'),null);
    await p.load();assert.equal(p.$('#current-stage').disabled,true);
    assert.match(p.$('#current-target-name').textContent,/尚未選擇/);
    clickTarget(p,'TEST-DOOR');assert.equal(p.$('#current-stage').disabled,false);
    assert.equal(p.$('[data-target="TEST-DOOR"]').getAttribute('aria-pressed'),'true');
    const search=p.$('#target-search');search.value='NO SUCH TARGET';search.dispatchEvent(new p.w.Event('input'));
    assert.equal(p.w.document.querySelectorAll('[data-target]').length,0);assert.equal(p.$('#clear-target-filters').hidden,false);
    p.$('#clear-target-filters').click();assert.equal(p.w.document.querySelectorAll('[data-target]').length,47);
    assert.equal(p.$('#decision-reason').closest('details'),null);assert.match(p.$('#decision-reason').textContent,/Fixture evidence/);
    assert.ok(p.$('[data-source="A-DOOR"] .source-button').getAttribute('aria-describedby'));
    assert.deepEqual(p.errors,[]);
  } finally {p.close();}
});

test('precision mapping evidence follows suggestions, staging, approval, keep, undo and protected sources',async()=>{
  const p=await boot();try {
    assert.equal(p.$('#relation-name').textContent,'—');await p.load();
    assert.equal(p.$('#relation-name').textContent,'TEST-DOOR');
    assert.match(p.$('#relation-label').textContent,/建議.*尚未核准/);
    assert.match(p.$('#relation-properties').textContent,/ACI 7.*Continuous.*Default/);
    assert.equal(p.$('[data-target="TEST-PLANT"] .column-weight').textContent,'0.09 mm');
    assert.ok(p.$('.assignment-space').firstElementChild.classList.contains('inspector'));
    assert.equal(p.$('#bulk-row').closest('.inspector'),p.$('.inspector'));
    clickTarget(p,'TEST-FURN');p.$('#current-stage').click();
    assert.equal(p.$('#relation-name').textContent,'TEST-FURN');assert.match(p.$('#relation-label').textContent,/暫定.*尚未核准/);
    assert.match(p.$('#relation-properties').textContent,/HIDDEN/);
    p.$('#current-approve').click();assert.equal(p.$('#relation-label').textContent,'已人工確認');
    p.$('#current-keep').click();assert.equal(p.$('#relation-label').textContent,'已確認保留原圖層');
    assert.equal(p.$('#relation-name').textContent,'A-DOOR');assert.equal(p.$('#relation-properties').textContent,'');
    p.$('#undo-btn').click();assert.equal(p.$('#relation-name').textContent,'TEST-FURN');
    currentSource(p,'0');assert.match(p.$('#relation-label').textContent,/系統保護/);assert.equal(p.$('#relation-name').textContent,'0');
    p.$('#next-page').click();p.$('#next-page').click();currentSource(p,'UNKNOWN');
    assert.equal(p.$('#relation-name').textContent,'—');assert.equal(p.$('#relation-properties').textContent,'');
    assert.equal(p.$('.preview-enlarge-hint'),null);
    assert.deepEqual(p.errors,[]);
  }finally{p.close();}
});

test('cross-page batch approval and an unapproved draft survive a fresh document only after explicit restore',async()=>{
  const first=await boot();let storage;
  try {await saveFixtureReview(first);storage=first.storage();assert.deepEqual(first.errors,[]);}finally{first.close();}
  const p=await boot({storage});try {
    assert.equal(p.$('#stat-approved').textContent,'0');assert.equal(p.$('#restore-review').hidden,false);
    p.$('#restore-review').click();await until(()=>p.$('#stat-approved').textContent==='59','restore approvals');
    assert.match(p.$('#current-target').textContent,/UNKNOWN.*TEST-DOOR.*尚未核准/);
    assert.equal(p.$('#current-stage').disabled,true,'prepared target must remain unselected after restore');
    assert.equal(p.$('#current-approve').disabled,false,'restored pending draft can still be reviewed');
    assert.equal(p.calls.some(([url])=>url.includes('/convert')||url.includes('/semantic-suggest')),false);
    assert.deepEqual(p.errors,[]);
  }finally{p.close();}
});

test('rescoring updates suggestions while retaining approvals, drafts, selection and undo',async()=>{
  const rescoredSuggestions=suggestions.map(row=>({...row,target:'TEST-FURN',reason:'Updated content evidence'}));
  const p=await boot({rescoredSuggestions});try {
    assert.equal(p.$('#rescore-btn').disabled,true);
    await saveFixtureReview(p);
    p.$('[data-source="UNKNOWN"] input[type="checkbox"]').click();
    const selected=p.$('#selected-count').textContent;
    p.$('#rescore-btn').click();
    await until(()=>p.calls.some(([url])=>url==='/api/jobs/'+JOB+'/suggest')&&!p.$('#rescore-btn').disabled,'rescore');
    assert.equal(p.$('#stat-approved').textContent,'59');
    assert.equal(p.$('#relation-name').textContent,'TEST-DOOR');
    assert.match(p.$('#relation-label').textContent,/暫定/);
    assert.equal(p.$('#selected-count').textContent,selected);
    currentSource(p,'SOURCE-060');
    assert.equal(p.$('#relation-name').textContent,'TEST-FURN');
    p.$('#undo-btn').click();
    assert.equal(p.$('#relation-name').textContent,'TEST-DOOR');
    assert.equal(p.$('#stat-approved').textContent,'59');
    assert.equal(p.calls.some(([url])=>String(url).endsWith('/convert')),false);
    assert.deepEqual(p.errors,[]);
  }finally{p.close();}
});

test('adding zero to a standard preserves compatible approvals, drafts, selection and raw metadata',async()=>{
  const extended={...copy(actualStandard),version:'0.0.2',naming_policy:{zero:'empty_unknown_only'},
    layers:[...copy(actualStandard.layers),{name:'0',aci:7,linetype:'Continuous',lineweight:-3,category:'system'}]};
  const normalized={...copy(extended)};delete normalized.naming_policy;
  const p=await boot({normalizedStandard:normalized});let storage;
  try {
    await saveFixtureReview(p);p.$('[data-source="UNKNOWN"] input[type="checkbox"]').click();
    const selected=p.$('#selected-count').textContent;
    Object.defineProperty(p.$('#standard-file'),'files',{configurable:true,value:[{name:'updated-standard.json',text:async()=>JSON.stringify(extended)}]});
    p.$('#standard-file').dispatchEvent(new p.w.Event('change'));
    await until(()=>p.$('#decision-dialog').open,'standard change');
    p.$('#decision-dialog').returnValue='preserve';p.$('#decision-dialog').close();
    await until(()=>!p.$('#rescore-btn').disabled,'standard applied');
    assert.equal(p.$('#stat-approved').textContent,'59');
    assert.equal(p.$('#selected-count').textContent,selected);
    assert.equal(p.$('#relation-name').textContent,'TEST-DOOR');assert.match(p.$('#relation-label').textContent,/暫定/);
    assert.match(p.$('#target-count').textContent,/48/);
    await until(()=>JSON.parse(p.w.localStorage.getItem('layerlab.review.v1.'+JOB)||'{}').standardVersion===extended.version,'updated standard saved');
    storage=p.storage();
    const record=JSON.parse(storage['layerlab.review.v1.'+JOB]);
    const core=require('../src/dwg-layer-standardizer/ui/workbench-core.js');
    assert.equal(record.identity.standard,await core.fingerprint(extended));
    assert.deepEqual(p.errors,[]);
  }finally{p.close();}
  const restored=await boot({storage});try {
    restored.$('#restore-review').click();await until(()=>!restored.$('#restore-with-standard').hidden,'offer original standard');
    assert.equal(restored.$('#stat-approved').textContent,'0');
    restored.$('#restore-with-standard').click();
    Object.defineProperty(restored.$('#restore-standard-file'),'files',{configurable:true,value:[{text:async()=>JSON.stringify(extended)}]});
    restored.$('#restore-standard-file').dispatchEvent(new restored.w.Event('change'));
    await until(()=>restored.$('#stat-approved').textContent==='59','restore updated standard');
    assert.match(restored.$('#relation-label').textContent,/暫定/);assert.deepEqual(restored.errors,[]);
  }finally{restored.close();}
});

test('restore refuses a changed standard, changed inventory and an expired server job without losing the saved record',async()=>{
  const seed=await boot();let storage;try{await saveFixtureReview(seed);storage=seed.storage();}finally{seed.close();}
  for(const options of [{standard:{...actualStandard,version:'changed'}},{serverInventory:{...inventory,sha256:'different source'}},{expiredJob:true}]) {
    const p=await boot({...options,storage});try {
      p.$('#restore-review').click();await until(()=>!p.$('#error-panel').hidden,'restore error');
      assert.equal(p.$('#stat-approved').textContent,'0');assert.equal(p.$('#stat-layers').textContent,'—');
      assert.ok(p.w.localStorage.getItem('layerlab.review.v1.'+JOB));
      assert.equal(p.calls.some(([url])=>url.includes('/convert')),false);
    }finally{p.close();}
  }
});

test('unavailable browser storage is visible and prompts before leaving unsaved review',async()=>{
  const p=await boot({storageFailure:true});try {
    await p.load();clickTarget(p,'TEST-DOOR');p.$('#current-stage').click();
    await until(()=>p.$('#review-save-status').textContent.includes('草稿未保存'),'storage failure');
    assert.equal(p.$('#export-btn').disabled,false);
    const event=new p.w.Event('beforeunload',{cancelable:true});p.w.dispatchEvent(event);assert.equal(event.defaultPrevented,true);
    assert.equal(p.w.localStorage.getItem('layerlab.review.v1.'+JOB),null);
    assert.equal(p.$('#review-save-status').classList.contains('save-error'),true);
  }finally{p.close();}
});

test('another tab updating the same review pauses autosave until an explicit takeover',async()=>{
  const p=await boot();try {
    await p.load();await p.settle();const saved=p.w.localStorage.getItem('layerlab.review.v1.'+JOB);
    p.w.dispatchEvent(new p.w.StorageEvent('storage',{key:'layerlab.review.v1.'+JOB,newValue:saved}));
    assert.equal(p.$('#resume-save').hidden,false);p.$('#current-keep').click();
    await new Promise(r=>setTimeout(r,520));assert.equal(p.w.localStorage.getItem('layerlab.review.v1.'+JOB),saved);
    p.$('#resume-save').click();await until(()=>p.$('#decision-dialog').open,'takeover confirmation');
    p.$('#decision-dialog').returnValue='resume';p.$('#decision-dialog').close();await p.settle();
    assert.equal(JSON.parse(p.w.localStorage.getItem('layerlab.review.v1.'+JOB)).actions.find(a=>a.source==='A-DOOR').decision,'keep');
  }finally{p.close();}
});

test('loading another drawing preserves the first draft and offers both on next launch',async()=>{
  const options={},p=await boot(options);let storage;
  try {
    await p.load();p.$('#current-keep').click();await p.settle();
    const first=p.w.localStorage.getItem('layerlab.review.v1.'+JOB),otherJob=webcrypto.randomUUID();
    options.demoInventory={...copy(inventory),job_id:otherJob,filename:'second.dxf'};
    p.$('#demo-btn').click();await until(()=>!!p.w.localStorage.getItem('layerlab.review.v1.'+otherJob),'second drawing saved');
    assert.equal(p.w.localStorage.getItem('layerlab.review.v1.'+JOB),first);
    storage=p.storage();
  }finally{p.close();}
  const next=await boot({storage});try {
    assert.equal(next.$('#review-drafts').hidden,false);assert.equal(next.$('#review-drafts').options.length,2);
    next.$('#review-drafts').value=JOB;next.$('#review-drafts').dispatchEvent(new next.w.Event('change'));
    assert.match(next.$('#review-resume-note').textContent,/review-fixture/);
    next.$('#restore-review').click();await until(()=>next.$('#stat-approved').textContent==='1','selected older draft restored');
  }finally{next.close();}
});

test('default standard label becomes the imported filename and survives undo and draft restore without changing standard identity',async()=>{
  const p=await boot();let storage;
  const fileName='Architecture-2026.json';
  const verifyLabel=(view,label)=>{
    assert.equal(view.$('#side-profile strong').textContent,label);
    assert.equal(view.$('#target-standard-version').textContent,label+' · '+actualStandard.version);
    assert.equal(view.$('#standard-summary').textContent,'標準：'+label+' · '+actualStandard.version);
  };
  async function importStandard(answer) {
    Object.defineProperty(p.$('#standard-file'),'files',{configurable:true,value:[{name:fileName,text:async()=>JSON.stringify(actualStandard)}]});
    p.$('#standard-file').dispatchEvent(new p.w.Event('change'));
    await until(()=>p.$('#decision-dialog').open,'standard confirmation');
    assert.match(p.$('#dialog-message').textContent,/Architecture-2026\.json/);
    p.$('#decision-dialog').returnValue=answer;p.$('#decision-dialog').close();
    await until(()=>p.$('#workbench').getAttribute('aria-busy')==='false','standard switch finished');
  }
  try {
    verifyLabel(p,'default');await p.load();verifyLabel(p,'default');
    await importStandard('cancel');verifyLabel(p,'default');
    await importStandard('preserve');verifyLabel(p,fileName);
    p.$('#undo-btn').click();verifyLabel(p,'default');
    await importStandard('preserve');
    const draftKey='layerlab.review.v1.'+JOB;
    await until(()=>JSON.parse(p.storage()[draftKey]||'null')?.standardLabel===fileName,'imported standard saved');
    storage=p.storage();
    const record=JSON.parse(storage[draftKey]);
    const core=require('../src/dwg-layer-standardizer/ui/workbench-core.js');
    assert.equal(record.identity.standard,await core.fingerprint(actualStandard));
    assert.deepEqual(p.errors,[]);
  }finally{p.close();}
  const next=await boot({storage});try {
    verifyLabel(next,'default');next.$('#restore-review').click();
    await until(()=>next.$('#target-standard-version').textContent.startsWith(fileName),'restored standard label');
    verifyLabel(next,fileName);
  }finally{next.close();}
});


test('verified DXF and DWG success messages match their download and save actions',async()=>{
  for(const format of ['DXF','DWG']) {
    const result={output:'verified.'+format.toLowerCase(),download_prefix:'/downloads/',mapping:'mapping.json',validation:'validation.json',dws_endpoint:'/api/jobs/'+JOB+'/dws',report:{status:'PASS',entity_count_before:70,entity_count_after:70,removed_source_layers_verified:format==='DWG'?['OLD-WALL','OLD-DOOR']:[]}};
    const p=await boot({demoInventory:{...copy(inventory),filetype:format},convertResult:result});
    try {
      await p.load();p.$('#select-filtered').click();p.$('#bulk-keep').click();
      assert.equal(p.$('#dws-btn').disabled,true);
      assert.equal(p.$('#convert-btn').disabled,false);p.$('#convert-btn').click();
      await until(()=>!p.$('#results').hidden,'verified result');
      const message=p.$('#toast').textContent;
      if(format==='DXF') {assert.match(message,/DXF.*下載/);assert.doesNotMatch(message,/DWG/);assert.match(p.$('#results a').textContent,/verified.dxf/);assert.match(p.$('#dws-btn').textContent,/僅適用 DWG/);}
      else {
        const labels=[...p.w.document.querySelectorAll('#results button')].map(node=>node.textContent);
        assert.match(message,/DWG 儲存位置/);assert.ok(labels.some(label=>/儲存標準化 DWG/.test(label)));
        assert.equal(p.$('#dws-btn').disabled,false);assert.equal(p.$('#dws-btn').textContent,'產生 DWS');
        assert.match(p.$('#results p').textContent,/已移除 2 個映射來源圖層/);
      }
      assert.deepEqual(p.errors,[]);
    } finally {p.close();}
  }
});

test('optional DWS action preserves the verified DWG result on DWS failure',async()=>{
  const result={output:'verified_standardized.dwg',download_prefix:'/downloads/',mapping:'mapping.json',validation:'validation.json',dws_endpoint:'/api/jobs/'+JOB+'/dws',report:{status:'PASS',entity_count_before:70,entity_count_after:70}};
  const dwsResult={status:'FAILED',primary_dwg_status:'PASS',message:'DWG 已完成、DWS 未產生。',detail:'AutoCAD load rejected fixture'};
  const p=await boot({demoInventory:{...copy(inventory),filetype:'DWG'},convertResult:result,dwsResult});
  try {
    await p.load();p.$('#select-filtered').click();p.$('#bulk-keep').click();p.$('#convert-btn').click();
    await until(()=>!p.$('#results').hidden,'verified DWG result');
    const dwsButton=p.$('#dws-btn');
    dwsButton.click();await until(()=>/DWS 未產生/.test(p.$('.dws-status').textContent),'DWS failure status');
    assert.match(p.$('#results strong').textContent,/DWG.*Save\/Reopen/);
    assert.ok([...p.w.document.querySelectorAll('#results button')].some(node=>/儲存標準化 DWG/.test(node.textContent)));
    assert.deepEqual(p.errors,[]);
  } finally {p.close();}
});

test('conversion recovers only the current run after a dropped response',async()=>{
  const result={output:'verified_standardized.dxf',download_prefix:'/downloads/',mapping:'mapping.json',validation:'validation.json',report:{status:'PASS'}};
  for(const [failure,recovery] of [['network','current'],['network','failed'],['network','old'],['http','current']]) {
    const p=await boot({convertResult:result,conversionErrors:[null,failure],recoverResult:recovery});
    try {
      await p.load();p.$('#select-filtered').click();p.$('#bulk-keep').click();
      p.$('#convert-btn').click();
      await until(()=>!p.$('#results').hidden,'first conversion');
      p.$('#convert-btn').click();
      await until(()=>p.calls.filter(([url])=>url.includes('/convert?run_id=')).length===2,'new conversion');
      await until(()=>!p.$('#convert-btn').disabled,'second conversion finishes',4500);
      const [first,second]=p.calls.filter(([url])=>url.includes('/convert?run_id=')).map(([url])=>url.split('=')[1]);
      assert.notEqual(first,second);
      const requests=p.calls.filter(([url])=>url.includes('/runs/')||url.includes('/result'));
      const expectedRequest=['/api/jobs/'+JOB+'/runs/'+second,'GET'];
      assert.deepEqual(requests,failure==='http'?[]:recovery==='current'?[expectedRequest,expectedRequest,expectedRequest]:[expectedRequest]);
      const recovered=failure==='network'&&recovery==='current';
      assert.equal(p.$('#results').hidden,!recovered);
      assert.equal(p.$('#error-panel').hidden,recovered);
      if(!recovered)assert.match(p.$('#error-message').textContent,/Connection lost|Second conversion rejected|Native validation failed/);
      assert.deepEqual(p.errors,[]);
    } finally {p.close();}
  }
});

test('a saved review with legacy object evidence restores and saves a summary fingerprint',async()=>{
  const legacy={...copy(inventory),objects:[{handle:'ABC'}]};
  const first=await boot({demoInventory:legacy});
  let storage;
  try {
    await saveFixtureReview(first);
    storage=first.storage();
  } finally {first.close();}
  const restored=await boot({storage,serverInventory:legacy});
  try {
    restored.$('#restore-review').click();
    await until(()=>restored.$('#stat-approved').textContent==='59','legacy draft restore');
    await restored.settle();
    const key=Object.keys(storage)[0];
    assert.notEqual(JSON.parse(storage[key]).identity.inventory,
      JSON.parse(restored.storage()[key]).identity.inventory);
    assert.ok(restored.calls.some(([url])=>url.endsWith('/files/inventory.json')));
  } finally {restored.close();}
});

test('DWS stays available after mapping and model receipts, then offers a reusable save action',async()=>{
  const result={output:'verified_standardized.dwg',download_prefix:'/downloads/',mapping:'mapping.json',validation:'validation.json',dws_endpoint:'/api/jobs/'+JOB+'/dws',report:{status:'PASS',entity_count_before:70,entity_count_after:70}};
  let publish,picks=0,saves=0;
  const dwsResult=new Promise(resolve=>{publish=resolve;});
  const savePicker=async options=>{
    assert.match(options.suggestedName,/\.dws$/);
    picks++;
    return {createWritable:async()=>({write:async()=>{},close:async()=>{saves++;},abort:async()=>{}})};
  };
  const p=await boot({demoInventory:{...inventory,filetype:'DWG'},convertResult:result,dwsResult,savePicker,
    planResult:{approved:true,download:'/downloads/mapping-draft.json'},
    semantic:{available:true,model:'fixture',base_url:'https://provider.invalid/v1'},
    modelResult:{engine:'semantic-model',suggestions,download:'/downloads/model-receipt.json'}});
  try {
    await p.load();p.$('#select-filtered').click();p.$('#bulk-keep').click();p.$('#convert-btn').click();
    await until(()=>!p.$('#dws-btn').disabled,'DWS available');
    const dwgSave=p.$('#results .result-actions button');
    p.$('#export-btn').click();
    await until(()=>!p.$('#mapping-result').hidden&&!p.$('#model-suggest-btn').disabled,'mapping receipt');
    assert.equal(p.$('#results .result-actions button'),dwgSave);
    p.$('#model-suggest-btn').click();
    await until(()=>p.$('#decision-dialog').open,'model consent');
    p.$('#decision-dialog').returnValue='recognize';p.$('#decision-dialog').close();
    await until(()=>!p.$('#model-result').hidden&&!p.$('#dws-btn').disabled,'model receipt');
    assert.equal(p.$('#results .result-actions button'),dwgSave);
    assert.equal(p.$('#mapping-result').hidden,false);
    p.$('#dws-btn').click();
    assert.equal(p.$('#import-btn').disabled,true);
    assert.equal(picks,0);
    publish({status:'PASS',output:'verified.dws',validation:'dws-validation.json',report:{dws:{actual_autocad_load:true}}});
    const saveButton=()=>[...p.w.document.querySelectorAll('#results button')].find(button=>button.textContent==='另存已驗證 DWS');
    await until(()=>saveButton()&&!saveButton().disabled,'DWS save available');
    assert.equal(picks,0);
    for(const expected of [1,2]) {
      saveButton().click();
      await until(()=>saves===expected&&saveButton()&&!saveButton().disabled,'save completed');
    }
    assert.equal(p.calls.filter(([url])=>url.endsWith('/dws')).length,1);
    assert.equal(p.$('#error-panel').hidden,true);
    assert.deepEqual(p.errors,[]);
  } finally {p.close();}
});

test('draft retention prunes only after a successful save',async()=>{
  const keys=Array.from({length:20},()=>webcrypto.randomUUID());
  const storage=Object.fromEntries(keys.map((jobId,index)=>['layerlab.review.v1.'+jobId,JSON.stringify({
    schema:'layerlab-review/v1',identity:{jobId},filename:'old.dxf',savedAt:new Date(1000*index).toISOString()
  })]));
  for(const storageFailure of [true,false]) {
    const p=await boot({storage,storageFailure});
    try {
      await p.load();
      await until(()=>p.$('#review-save-status').textContent.includes(storageFailure?'草稿未保存':'草稿已保存'),'save finished');
      const retained=p.storage();
      assert.equal(Object.keys(retained).length,20);
      assert.equal(Object.hasOwn(retained,'layerlab.review.v1.'+keys[0]),storageFailure);
      assert.equal(Object.hasOwn(retained,'layerlab.review.v1.'+JOB),!storageFailure);
    } finally {p.close();}
  }
});

test('model consent shows its destination and resets the optional data selection each time',async()=>{
  const received=[];
  const p=await boot({semantic:{available:true,model:'fixture',base_url:'https://provider.invalid/v1'},
    onModelRequest:payload=>received.push(payload.include_text_samples)});
  try {
    await p.load();
    for(const optedIn of [true,false]) {
      p.$('#model-suggest-btn').click();
      await until(()=>p.$('#decision-dialog').open,'model consent');
      assert.match(p.$('#dialog-message').textContent,/https:\/\/provider\.invalid\/v1/);
      assert.equal(p.$('#dialog-checkbox').checked,false);
      assert.equal(p.$('#dialog-option').hidden,false);
      p.$('#dialog-checkbox').checked=optedIn;
      p.$('#decision-dialog').returnValue='recognize';p.$('#decision-dialog').close();
      await until(()=>received.at(-1)===optedIn&&!p.$('#model-suggest-btn').disabled,'model completed');
    }
    assert.deepEqual(received,[true,false]);
  } finally {p.close();}
});

test('cleanup previews outputs, excludes the open job and only confirms selected candidates',async()=>{
  const older=webcrypto.randomUUID(),requests=[];
  const job={filename:'fixture.dwg',last_used:'2026-07-01T08:00:00Z',has_outputs:true};
  const p=await boot({cleanupJobs:[{...job,job_id:older},{...job,job_id:JOB}],
    onCleanup:payload=>{requests.push(payload);return {removed:[older],skipped:[],failed:[]};}});
  try {
    await p.load();
    p.$('#cleanup-btn').click();await until(()=>p.$('#cleanup-dialog').open,'cleanup preview');
    assert.equal(p.$('#cleanup-confirm').disabled,true);
    assert.equal(p.w.document.querySelectorAll('#cleanup-jobs input').length,1);
    assert.match(p.$('#cleanup-jobs').textContent,/含圖檔成果/);
    assert.deepEqual(requests,[]);
    p.$('#cleanup-select-all').checked=true;p.$('#cleanup-select-all').dispatchEvent(new p.w.Event('change'));
    p.$('#cleanup-dialog').returnValue='remove';p.$('#cleanup-dialog').close();
    await until(()=>requests.length===1,'cleanup submitted');
    assert.deepEqual(requests,[{job_ids:[older]}]);
  } finally {p.close();}
});

test('cleanup marks the saved draft unavailable while preserving decisions for backup and manual deletion',async()=>{
  const jobId=webcrypto.randomUUID(),key='layerlab.review.v1.'+jobId;
  const record={schema:'layerlab-review/v1',identity:{jobId},filename:'archived.dwg',standardVersion:'1',
    savedAt:'2026-07-01T08:00:00Z',actions:[{source:'A-WALL',target:'A-wall',decision:'map'}]};
  const backups=[];
  const first=await boot({storage:{[key]:JSON.stringify(record)},
    cleanupJobs:[{job_id:jobId,filename:record.filename,last_used:record.savedAt,has_outputs:true}],
    onCleanup:()=>({removed:[jobId],skipped:[],failed:[]}),
    onBackup:(name,blob)=>backups.push({name,blob})});
  let storage;
  try {
    assert.equal(first.$('#restore-review').disabled,false);
    first.$('#cleanup-btn').click();
    await until(()=>first.$('#cleanup-dialog').open,'cleanup preview');
    first.$('#cleanup-select-all').checked=true;
    first.$('#cleanup-select-all').dispatchEvent(new first.w.Event('change'));
    first.$('#cleanup-dialog').returnValue='remove';first.$('#cleanup-dialog').close();
    await until(()=>!first.$('#backup-review').hidden&&!first.$('#backup-review').disabled,'draft marked');
    assert.match(first.$('#review-save-status').textContent,/來源暫存已清理/);
    assert.equal(first.$('#restore-review').disabled,true);
    first.$('#backup-review').click();
    assert.equal(backups[0].name,'archived.dwg.review.json');
    assert.deepEqual(JSON.parse(await backups[0].blob.text()),{...record,sourceRemoved:true});
    storage=first.storage();
  } finally {first.close();}

  const next=await boot({storage});
  try {
    assert.equal(next.$('#restore-review').disabled,true);
    assert.equal(next.$('#backup-review').hidden,false);
    next.$('#discard-review').click();
    await until(()=>next.$('#decision-dialog').open,'manual discard confirmation');
    next.$('#decision-dialog').returnValue='discard';next.$('#decision-dialog').close();
    await until(()=>!next.storage()[key],'draft removed');
    assert.equal(next.$('#backup-review').hidden,true);
  } finally {next.close();}
});

test('save button falls back cleanly to browser download when createWritable is blocked in embedded browsers',async()=>{
  const result={output:'verified_standardized.dwg',download_prefix:'/downloads/',mapping:'mapping.json',validation:'validation.json',dws_endpoint:'/api/jobs/'+JOB+'/dws',report:{status:'PASS',entity_count_before:70,entity_count_after:70}};
  const downloads=[];
  const savePicker=async()=>({
    createWritable:async()=>{throw Object.assign(new Error('The request is not allowed by the user agent or the platform in the current context.'),{name:'NotAllowedError'});}
  });
  const p=await boot({demoInventory:{...copy(inventory),filetype:'DWG'},convertResult:result,savePicker,
    onDownload:(href,download)=>downloads.push({href,download})});
  try {
    await p.load();p.$('#select-filtered').click();p.$('#bulk-keep').click();p.$('#convert-btn').click();
    await until(()=>!p.$('#results').hidden,'verified DWG result');
    assert.match(p.$('.dws-status').textContent,/Laytrans\.arx.*acad\.exe/);
    assert.ok(p.$('#results .result-direct-link'));
    p.$('#results .result-save').click();
    await until(()=>downloads.length===1,'fallback download triggered');
    assert.deepEqual(downloads,[{href:'/downloads/verified_standardized.dwg',download:'verified_standardized.dwg'}]);
    assert.equal(p.$('#error-panel').hidden,true);
    assert.match(p.$('#toast').textContent,/瀏覽器下載/);
    assert.deepEqual(p.errors,[]);
  } finally {p.close();}
});

test('toast displays concise single-line summary while error panel keeps full multi-line detail',async()=>{
  const result={output:'verified_standardized.dwg',download_prefix:'/downloads/',mapping:'mapping.json',validation:'validation.json',dws_endpoint:'/api/jobs/'+JOB+'/dws',report:{status:'PASS',entity_count_before:70,entity_count_after:70}};
  const dwsResult={status:'FAILED',primary_dwg_status:'PASS',message:'DWG 已完成、DWS 未產生。',detail:'第一行摘要錯誤\n第二行技術細節\n第三行堆疊'};
  const p=await boot({demoInventory:{...copy(inventory),filetype:'DWG'},convertResult:result,dwsResult});
  try {
    await p.load();p.$('#select-filtered').click();p.$('#bulk-keep').click();p.$('#convert-btn').click();
    await until(()=>!p.$('#results').hidden,'verified DWG result');
    p.$('#dws-btn').click();
    await until(()=>!p.$('#error-panel').hidden,'error panel shown');
    assert.match(p.$('#error-message').textContent,/第二行技術細節/);
    assert.doesNotMatch(p.$('#toast').textContent,/第二行技術細節/);
    assert.match(p.$('#toast').textContent,/第一行摘要錯誤/);
    assert.deepEqual(p.errors,[]);
  } finally {p.close();}
});
