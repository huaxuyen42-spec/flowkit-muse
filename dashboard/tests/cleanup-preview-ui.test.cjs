/* Real browser; every API/socket is intercepted. Only mocked cleanup routes allowed; no request reaches live services. */
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
const origin = process.env.UI_TEST_URL || 'http://127.0.0.1:4177'
const ids = ['10000000-0000-4000-8000-000000000001', '10000000-0000-4000-8000-000000000002', '10000000-0000-4000-8000-000000000003']
const batch = '20000000-0000-4000-8000-000000000001'
const jobs = ids.slice(0,2).map((id,n) => ({ id, name: n ? 'Completed' : 'Draft', status: n ? 'COMPLETED' : 'DRAFT', current_stage: n ? 'FINALIZING' : 'DRAFT', created_at:'2026-01-01', image_prompt:'test', clips:[], references:[], final_video:null, generated_image:null }))
function response(scope, mode) {
  const expanded=mode==='exec-expand'
  const keys = expanded ? ids : scope.job_ids || ids
  const rows = keys.map(id => ({ job_id:id, name:id===ids[0]?'Draft':'Completed', status:id===ids[0]?'DRAFT':'COMPLETED', action:id===ids[0]?'DELETE_JOB':'ARCHIVE_COMPLETED', decision:id===ids[0]?'BLOCKED':'ELIGIBLE', reason:id===ids[0]?'LOCAL_WRITER_ACTIVE':null,
    preserved_final:id===ids[0]?null:{asset_id:id+'-final'}, candidates:id===ids[0]?[]:[{category:'CLIP',relative_path:id+'/clips/clip_01.mp4',size_bytes:2097152}], exclusions:[] }))
  if (['exec-delete','exec-delete-zero','exec-two','exec-independent','exec-expand'].includes(mode)) for (const r of rows) { r.decision='ELIGIBLE';r.reason=null;r.action='DELETE_JOB';r.status='DRAFT';r.preserved_final=null;r.candidates=[{category:'REFERENCE',relative_path:r.job_id+'/references/source.png',size_bytes:2097152}] }
  if (mode==='waiting-blocked') for (const r of rows) { r.decision='BLOCKED';r.reason='LOCAL_WRITER_ACTIVE';r.inactivity='ACTIVE';r.status='WAITING_CONNECTION';r.action='DELETE_JOB';r.preserved_final=null;r.candidates=[] }
  if (['exec-zero','exec-delete-zero'].includes(mode)) for (const r of rows) { r.candidates=[];r.already_cleaned=true }
  if (mode==='empty') for (const r of rows) { r.candidates=[]; r.exclusions=[{category:'CLIP',relative_path:null,reason:'OWNERSHIP_OR_FILE_UNVERIFIED'}] }
  const files=rows.flatMap(r=>r.candidates), missing=mode==='partial'?['item']:[]
  const data={ preview_only:true, executable:false, version:'unified-job-cleanup-preview-v2', fingerprint:'a'.repeat(64), coverage_complete:mode!=='partial',
    scope:{...scope,job_ids:keys,selected_job_ids:scope.job_ids || [],input_batch_ids:(scope.input_batch_id||expanded)?[batch]:[],batches:(scope.input_batch_id||expanded)?[{id:batch,name:'Full batch',job_ids:keys}]:[],unmaterialized_item_ids:missing},jobs:rows,
    summary:{directly_selected_jobs:scope.job_ids?.length || 0,expanded_batches:(scope.input_batch_id||expanded)?1:0,references:files.filter(f=>f.category==='REFERENCE').length,permanent_jobs:rows.filter(r=>r.decision==='ELIGIBLE'&&r.action==='DELETE_JOB').length,archive_jobs:rows.filter(r=>r.decision==='ELIGIBLE'&&r.action==='ARCHIVE_COMPLETED').length,selected_jobs:keys.length,eligible_jobs:rows.filter(r=>r.decision==='ELIGIBLE').length,blocked_jobs:rows.filter(r=>r.decision==='BLOCKED').length,unresolved_jobs:0,unresolved_input_items:missing.length,preserved_finals:rows.filter(r=>r.preserved_final).length,candidate_bytes:files.length*2097152,images:0,clips:files.filter(f=>f.category==='CLIP').length,temps:0,excluded_files:rows.reduce((n,r)=>n+r.exclusions.length,0)} }
  if (mode==='malformed') data.summary.selected_jobs=99
  return data
}
async function setup(t,mode) {
  const browser=await chromium.launch({channel:'chrome',headless:true})
  t.after(()=>browser.close())
  const context=await browser.newContext({viewport:{width:1500,height:1000},serviceWorkers:'block'})
  const posts=[],outside=[],errors=[]
  let release, savedRun
  const removed=new Set()
  const gate=['loading','exec-pending'].includes(mode)?new Promise(r=>{release=r}):Promise.resolve()
  t.after(()=>release?.())
  await context.routeWebSocket('**/*',()=>{})
  await context.route('**/*',async route=>{
    const req=route.request(),url=new URL(req.url()),p=url.pathname
    if(url.origin!==origin){outside.push(req.url());return route.abort()}
    if(!p.startsWith('/api/')&&p!=='/health'&&p!=='/ws')return route.continue()
    if(req.method()!=='GET'){
      posts.push({path:p,method:req.method(),body:req.postDataJSON()})
      if (mode?.startsWith('exec-')) {
        const body=req.postDataJSON()
        if(p==='/api/production/cleanup/dry-runs' && body.preview_fingerprint) {
          if(mode==='exec-rejected') return route.fulfill({status:409,json:{detail:{code:'SCOPED_PREVIEW_CHANGED'}}})
          savedRun=mockRun(req.headers()['idempotency-key'],body.scope,mode)
          if(mode==='exec-prepare-lost') return route.abort()
          return route.fulfill({json:savedRun})
        }
        if(savedRun && p===`/api/production/cleanup/dry-runs/${savedRun.id}/execute`) {
          if(mode==='exec-stale') { savedRun.lifecycle='STALE'; return route.fulfill({status:409,json:{detail:{code:'SCOPED_PREVIEW_CHANGED'}}}) }
          if(mode==='exec-unknown' || (mode==='exec-independent' && savedRun.policy_snapshot.scope.job_ids[0]===ids[1])) { savedRun.lifecycle='EXECUTING'; return route.abort() }
          if(mode==='exec-pending') await gate
          if(['exec-partial','exec-partial-unknown','exec-partial-pending'].includes(mode)) {
            completeRun(savedRun);savedRun.lifecycle='COMPLETED_WITH_ERRORS';savedRun.receipt.management_complete=false;savedRun.receipt.job_results[0].outcome='FILES_PARTIAL'
            Object.assign(savedRun.items[0],{result_status:'FAILED_RETRYABLE',actual_reclaimed_bytes:0})
            Object.assign(savedRun.receipt,{deleted_count:0,deleted_bytes:0,failed_retryable_count:1,items:[{...savedRun.receipt.items[0],result_status:'FAILED_RETRYABLE',actual_reclaimed_bytes:0}]})
            if(mode==='exec-partial-pending') { savedRun.items[0].result_status='PENDING';savedRun.receipt.pending_count=1 }
            return route.fulfill({json:savedRun})
          }
          if(mode==='exec-failed') { savedRun.lifecycle='FAILED';return route.fulfill({json:savedRun}) }
          completeRun(savedRun)
          for(const id of savedRun.policy_snapshot.preview.scope.job_ids) removed.add(id)
          if(mode==='exec-lost')return route.abort()
          return route.fulfill({json:savedRun})
        }
        if(savedRun && p===`/api/production/cleanup/dry-runs/${savedRun.id}/retry`) { if(mode==='exec-partial-unknown') { savedRun.lifecycle='EXECUTING';return route.abort() } completeRun(savedRun);return route.fulfill({json:savedRun}) }
      }
      if(p!=='/api/production/cleanup/dry-runs') return route.abort()
      if(mode==='loading') await gate
      if(mode==='failure')return route.fulfill({status:409,json:{detail:'busy'}})
      return route.fulfill({json:response(req.postDataJSON().scope,mode==='waiting-refresh'?(posts.length===1?'waiting-blocked':'exec-delete'):mode)})
    }
    if(savedRun && p===`/api/production/cleanup/dry-runs/${savedRun.id}`) return route.fulfill({json:savedRun})
    let value=[]
    if(p==='/api/production/jobs')value=jobs.filter(j=>!removed.has(j.id))
    if(p==='/api/production/jobs'&&mode==='running')value=[...jobs,{...jobs[0],id:ids[2],name:'Running',status:'GENERATING_CLIPS',current_stage:'GENERATING_CLIPS'}]
    if(p==='/api/production/input-batches')value=[{id:batch,name:'Full batch',items:ids.map(job_id=>({job_id}))}]
    if(p==='/api/production/batches/eligible')value={count:1,job_ids:[ids[0]]}
    if(p==='/health'||p.endsWith('/status'))value={extension_connected:true,ws:{flow_url_supported:true},workers:[]}
    return route.fulfill({json:value})
  })
  const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message))
  await page.goto(origin+'/production')
  await page.getByLabel('Chọn Draft',{exact:true}).waitFor()
  t.after(()=>{assert.deepEqual(errors,[]);assert.deepEqual(outside,[]);assert.ok(posts.every(p=>p.method==='POST'&&(p.path==='/api/production/cleanup/dry-runs'||(mode?.startsWith('exec-')&&(/\/(execute|retry)$/.test(p.path))))))})
  return {page,posts,release}
}
async function cleanup(page){await page.getByRole('button',{name:'Xóa & Dọn dẹp',exact:true}).click()}
async function selectedPreview(page){await page.getByLabel('Chọn dọn Completed',{exact:true}).check();await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()}
const dialog=page=>page.getByRole('dialog')

test('cleanup selection independent from RUN, completed selectable in List/Card; exact selected scope',async t=>{
  const {page,posts}=await setup(t)
  assert.equal(await page.getByLabel('Chọn Completed',{exact:true}).isDisabled(),true)
  await page.getByLabel('Chọn Draft',{exact:true}).check()
  await cleanup(page)
  assert.equal(await page.getByLabel('Chọn dọn Draft',{exact:true}).isChecked(),false)
  await page.getByLabel('Chọn dọn Completed',{exact:true}).check()
  await page.getByRole('button',{name:'Thẻ',exact:true}).click()
  assert.equal(await page.getByLabel('Chọn dọn Completed',{exact:true}).isChecked(),true)
  await page.getByRole('button',{name:'Danh sách',exact:true}).click()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await dialog(page).getByText('2.00 MiB',{exact:true}).waitFor()
  assert.deepEqual(posts[0].body,{scope:{job_ids:[ids[1]]},manage_jobs:true})
  assert.match(await dialog(page).innerText(),/Xem trước không xóa file. Chỉ thực thi sau khi bạn xác nhận riêng./)
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).isDisabled(),true)
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  await page.getByRole('button',{name:'Chọn chạy',exact:true}).click()
  assert.equal(await page.getByLabel('Chọn Draft',{exact:true}).isChecked(),true)
  assert.equal(await page.getByLabel('Chọn Completed',{exact:true}).isChecked(),false)
  assert.equal(posts.length,1)
  await cleanup(page)
  assert.equal(await page.getByLabel('Chọn dọn Completed',{exact:true}).isChecked(),false)
})

test('whole batch sends only batch ID and shows authoritative extra job beyond loaded rows',async t=>{
  const {page,posts}=await setup(t)
  await cleanup(page);await page.getByLabel('Lô Auto Batch',{exact:true}).selectOption(batch)
  await page.getByRole('button',{name:'Xem trước toàn bộ lô Auto Batch',exact:true}).click()
  await dialog(page).getByText('4.00 MiB',{exact:true}).waitFor()
  assert.deepEqual(posts[0].body,{scope:{input_batch_id:batch},manage_jobs:true})
  assert.equal(await dialog(page).locator('dl div').filter({hasText:'Job trong phạm vi'}).locator('dd').innerText(),'3')
  assert.equal(await page.locator('.management-job').count(),2)
  assert.match(await dialog(page).innerText(),/không dùng số hàng đã tải/)
})

for(const mode of ['partial','empty','failure','malformed','loading'])test('preview state: '+mode,async t=>{
  const {page,posts,release}=await setup(t,mode)
  await cleanup(page)
  if(mode==='partial'){
    await page.getByLabel('Lô Auto Batch',{exact:true}).selectOption(batch)
    await page.getByRole('button',{name:'Xem trước toàn bộ lô Auto Batch',exact:true}).click()
    await dialog(page).getByRole('alert').filter({hasText:'Phạm vi chưa đầy đủ'}).waitFor()
  }else{
    await selectedPreview(page)
    if(mode==='loading'){await dialog(page).getByText('Đang xác minh phạm vi, final MP4 và file local…').waitFor();release()}
    if(mode==='failure'||mode==='malformed'){
      await dialog(page).getByRole('alert').waitFor()
      assert.equal(await dialog(page).locator('dl').count(),0)
    }else if(mode==='empty')await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).waitFor()
    else await dialog(page).getByText('2.00 MiB',{exact:true}).waitFor()
  }
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  assert.equal(posts.length,1)
})

test('multiple explicit jobs, exact mixed counts, responsive preview and Escape do not execute',async t=>{
  const {page,posts}=await setup(t)
  await cleanup(page)
  await page.getByRole('button',{name:'Chọn dọn các job đang hiển thị',exact:true}).click()
  await page.getByRole('button',{name:'Xem trước 2 job đã chọn',exact:true}).click()
  await dialog(page).getByText('2.00 MiB',{exact:true}).waitFor()
  assert.deepEqual(posts[0].body,{scope:{job_ids:ids.slice(0,2)},manage_jobs:true})
  assert.equal(await dialog(page).locator('dl div').filter({hasText:'Bị chặn / chưa xác minh'}).locator('dd').innerText(),'1 / 0')
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).count(),0)
  const path=require('node:path'),fs=require('node:fs')
  const artifacts=path.resolve(__dirname,'../../output/ui-05b3a-preview')
  fs.mkdirSync(artifacts,{recursive:true})
  await page.screenshot({path:path.join(artifacts,'desktop-preview.png')})
  await page.setViewportSize({width:390,height:844})
  assert.equal(await dialog(page).evaluate(el=>el.scrollWidth<=el.clientWidth+1),true)
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).scrollIntoViewIfNeeded()
  await page.screenshot({path:path.join(artifacts,'narrow-preview.png')})
  await page.keyboard.press('Escape')
  await dialog(page).waitFor({state:'hidden'})
  assert.equal(posts.length,1)
})


function mockRun(id,scope,mode) {
  const p=response(scope,mode)
  const item={id:'file',run_id:id,position:1,owner_type:'PRODUCTION_JOB',owner_id:ids[1],record_type:'production_asset',record_id:'clip',relative_path:ids[1]+'/clips/clip.mp4',expected_root:'production',reason_code:'COMPLETED_INTERMEDIATE',decision:'CANDIDATE',observed_size:2097152,observed_sha256:'c'.repeat(64),observed_mtime_ns:1,source_updated_at:null,source_evidence:{candidate_class:'COMPLETED_INTERMEDIATE'},result_status:'PENDING',actual_reclaimed_bytes:0,attempts:0,error_code:null,error:null}
  const items=p.jobs.flatMap(j=>j.candidates.map((f,n)=>({...item,id:j.job_id+'-'+n,owner_id:j.job_id,relative_path:f.relative_path,observed_size:f.size_bytes})))
  const count=items.length
  return {id,lifecycle:'READY',policy_snapshot:{policy_id:'unified-job-cleanup-v2',name:'Scoped',description:'Scoped only',enabled_candidate_classes:['COMPLETED_INTERMEDIATE'],minimum_ages:{COMPLETED_INTERMEDIATE:0},preview:p,scope},scan_started_at:'2026-01-01',scan_completed_at:'2026-01-01',candidate_fingerprint:'b'.repeat(64),candidate_count:count,protected_count:0,unknown_count:0,candidate_bytes:p.summary.candidate_bytes,protected_bytes:0,created_at:'2026-01-01',updated_at:'2026-01-01',receipt:null,items,totals:{total_count:count,total_bytes:p.summary.candidate_bytes,by_decision:{CANDIDATE:{count,bytes:p.summary.candidate_bytes},PROTECTED:{count:0,bytes:0},UNKNOWN:{count:0,bytes:0}}}}
}
function completeRun(run) {
  run.lifecycle='COMPLETED'
  for (const i of run.items) { i.result_status='DELETED';i.actual_reclaimed_bytes=i.observed_size;i.attempts=1 }
  run.receipt={action:'execute',executed_at:'2026-01-01',deleted_count:run.items.length,deleted_bytes:run.candidate_bytes,already_absent_count:0,skipped_protected_count:0,skipped_changed_count:0,failed_retryable_count:0,failed_terminal_count:0,pending_count:0,items:run.items.map(i=>({...i,expected_size:i.observed_size,expected_sha256:i.observed_sha256})),management_complete:true,job_results:run.policy_snapshot.preview.jobs.map(j=>({job_id:j.job_id,name:j.name,action:j.action,outcome:j.action==='DELETE_JOB'?'DELETED':'ARCHIVED'}))}
}
async function confirmCleanup(page) {
  const button=dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true})
  assert.equal(await button.isDisabled(),true)
  await dialog(page).getByRole('checkbox',{name:'Tôi xác nhận phạm vi xóa vĩnh viễn và lưu trữ đã nêu, giữ video cuối.',exact:true}).check()
  await button.click()
}

test('execution requires one preview confirmation; cancellation safe; durable receipt reports actual bytes',async t=>{
  const {page,posts}=await setup(t,'exec-success');await cleanup(page);await selectedPreview(page)
  await dialog(page).getByRole('button',{name:'Hủy',exact:true}).click()
  assert.equal(posts.length,1)
  await confirmCleanup(page)
  await dialog(page).getByText('Xem chi tiết',{exact:true}).click();await dialog(page).getByLabel('Biên lai dọn dung lượng',{exact:true}).waitFor()
  assert.match(await dialog(page).innerText(),/File xác nhận đã xóa: 1/)
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  assert.equal(posts.filter(p=>p.body.preview_fingerprint).length,1)
  assert.equal(await dialog(page).getByRole('button',{name:'Đã xem biên lai',exact:true}).count(),0)
  assert.equal(await page.evaluate(()=>localStorage.getItem('production.intermediate-cleanup.pending.v1')),null)
})

for (const mode of ['exec-lost','exec-unknown','exec-stale'])test('reload uses GET only after '+mode,async t=>{
  const {page,posts}=await setup(t,mode);await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByRole('alert').waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  await page.reload();await cleanup(page)
  await dialog(page).getByRole('button',{name:'Đọc biên lai (không xóa thêm)',exact:true}).click()
  await dialog(page).getByText(/Trạng thái đã lưu:/).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  if(mode==='exec-lost') await dialog(page).getByText('Xem chi tiết',{exact:true}).click()
  if(mode==='exec-lost') assert.match(await dialog(page).innerText(),/File xác nhận đã xóa: 1/)
  if(mode==='exec-unknown') {
    assert.equal(await dialog(page).getByRole('button',{name:'Đã xem biên lai',exact:true}).count(),0)
    assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).count(),0)
  }
  if(mode==='exec-stale') assert.equal(await dialog(page).getByRole('button',{name:'Đã xem biên lai',exact:true}).count(),0)
})

test('answered preparation rejection never executes or leaves a false UNKNOWN lock',async t=>{
  const {page,posts}=await setup(t,'exec-rejected');await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByRole('alert').waitFor()
  assert.match(await dialog(page).getByRole('alert').innerText(),/chưa gửi lệnh xóa/)
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,0)
  assert.equal(await page.evaluate(()=>localStorage.getItem('production.intermediate-cleanup.pending.v1')),null)
})

test('double-click while pending sends exactly one execution',async t=>{
  const {page,posts,release}=await setup(t,'exec-pending');await cleanup(page);await selectedPreview(page)
  await dialog(page).getByRole('checkbox',{name:'Tôi xác nhận phạm vi xóa vĩnh viễn và lưu trữ đã nêu, giữ video cuối.',exact:true}).check()
  const dispatched=page.waitForRequest(r=>r.url().endsWith('/execute'))
  await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).evaluate(el=>{el.click();el.click()})
  await dispatched
  await dialog(page).getByText('Đang xử lý yêu cầu đã xác nhận. Không gửi thêm lần nữa.',{exact:true}).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  release()
  await dialog(page).getByText('Xem chi tiết',{exact:true}).click();await dialog(page).getByLabel('Biên lai dọn dung lượng',{exact:true}).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
})

test('lost preparation response recovers READY via GET; execution still requires new explicit confirmation',async t=>{
  const {page,posts}=await setup(t,'exec-prepare-lost');await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByRole('alert').waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,0)
  await page.reload();await cleanup(page)
  await dialog(page).getByRole('button',{name:'Đọc biên lai (không xóa thêm)',exact:true}).click()
  await dialog(page).getByText('Trạng thái đã lưu: READY',{exact:true}).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,0)
  await confirmCleanup(page)
  await dialog(page).getByText('Xem chi tiết',{exact:true}).click();await dialog(page).getByLabel('Biên lai dọn dung lượng',{exact:true}).waitFor()
  assert.equal(posts.filter(p=>p.body.preview_fingerprint).length,1)
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
})

test('partial failure reports zero actual bytes and retries only after separate consent',async t=>{
  const {page,posts}=await setup(t,'exec-partial');await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByText('Xem chi tiết',{exact:true}).click();await dialog(page).getByLabel('Biên lai dọn dung lượng',{exact:true}).waitFor()
  assert.match(await dialog(page).innerText(),/Dung lượng xác nhận đã xóa: 0 bytes/)
  assert.equal(posts.filter(p=>p.path.endsWith('/retry')).length,0)
  await dialog(page).getByRole('checkbox',{name:'Tôi xác nhận phạm vi xóa vĩnh viễn và lưu trữ đã nêu, giữ video cuối.',exact:true}).check()
  await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).click()
  await dialog(page).getByText('Trạng thái đã lưu: COMPLETED',{exact:true}).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  assert.equal(posts.filter(p=>p.path.endsWith('/retry')).length,1)
  await dialog(page).getByText('Xem chi tiết',{exact:true}).click()
  assert.match(await dialog(page).innerText(),/File xác nhận đã xóa: 1/)
})


for (const mode of ['exec-zero','exec-delete','exec-delete-zero']) test('unified action: '+mode+' preserves exact scope and refreshes active list',async t=>{
  const {page,posts}=await setup(t,mode);await cleanup(page)
  const name=mode.startsWith('exec-delete')?'Draft':'Completed'
  await page.getByLabel('Chọn dọn '+name,{exact:true}).check()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await confirmCleanup(page)
  await dialog(page).getByText('Xem chi tiết',{exact:true}).click()
  const receipt=dialog(page).getByLabel('Biên lai dọn dung lượng',{exact:true});await receipt.waitFor()
  assert.match(await receipt.innerText(),mode.startsWith('exec-delete')?/Đã xóa vĩnh viễn/:/Đã lưu trữ; giữ video cuối/)
  if(mode.endsWith('zero')) assert.match(await receipt.innerText(),/Dung lượng xác nhận đã xóa: 0 bytes/)
  await page.getByLabel('Chọn dọn '+name,{exact:true}).waitFor({state:'hidden'})
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  assert.equal(posts.filter(p=>p.body.preview_fingerprint)[0].body.manage_jobs,true)
})

test('select visible includes all labels; actual activity is checked by backend',async t=>{
  const {page,posts}=await setup(t,'running');await cleanup(page)
  await page.getByRole('button',{name:'Chọn dọn các job đang hiển thị',exact:true}).click()
  assert.equal(await page.getByLabel('Chọn dọn Running',{exact:true}).isChecked(),true)
  assert.equal(await page.getByLabel('Chọn dọn Completed',{exact:true}).isChecked(),true)
  assert.equal(await page.getByLabel('Chọn dọn Draft',{exact:true}).isChecked(),true)
  assert.equal(posts.length,0)
})


test('inactive evidence refresh is read-only and cannot auto-submit deletion',async t=>{
  const {page,posts}=await setup(t,'waiting-refresh');await cleanup(page)
  await page.getByLabel('Chọn dọn Draft',{exact:true}).check()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await dialog(page).getByRole('status').filter({hasText:'tiến trình local'}).waitFor()
  assert.match(await dialog(page).innerText(),/tiến trình local đang giữ khóa ghi/)
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).count(),0)
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).waitFor()
  assert.equal(posts.length,2)
  assert.ok(posts.every(p=>p.path==='/api/production/cleanup/dry-runs'&&!p.body.preview_fingerprint))
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  assert.equal(posts.length,2)
})


test('success unlocks immediately for a second independent deletion; reload keeps history, not acknowledgment lock',async t=>{
  const {page,posts}=await setup(t,'exec-two');await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByText(/Xóa & Dọn dẹp đã hoàn tất/).waitFor()
  assert.equal(await page.evaluate(()=>localStorage.getItem('production.intermediate-cleanup.pending.v1')),null)
  const history=await dialog(page).getByRole('link',{name:'Lịch sử biên lai',exact:true}).getAttribute('href')
  assert.match(history,/storage\?run=/)
  assert.equal(await dialog(page).getByRole('button',{name:'Đã xem biên lai',exact:true}).count(),0)
  // Do not open details or acknowledge anything before starting another operation.
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  await page.getByLabel('Chọn dọn Completed',{exact:true}).waitFor({state:'hidden'})
  await page.getByLabel('Chọn dọn Draft',{exact:true}).check()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await confirmCleanup(page)
  await dialog(page).getByText(/Xóa & Dọn dẹp đã hoàn tất/).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,2)
  const prepares=posts.filter(p=>p.body.preview_fingerprint)
  assert.deepEqual(prepares.map(p=>p.body.scope.job_ids),[[ids[1]],[ids[0]]])
  assert.equal(await page.evaluate(()=>localStorage.getItem('production.intermediate-cleanup.pending.v1')),null)
  await page.reload();await cleanup(page)
  assert.equal(await dialog(page).count(),0)
  await page.getByRole('link',{name:'Lịch sử biên lai',exact:true}).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,2)
})

test('actually active draft shows primary actionable reason without false no-files message',async t=>{
  const {page}=await setup(t);await cleanup(page)
  await page.getByLabel('Chọn dọn Draft',{exact:true}).check()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await dialog(page).getByRole('status').filter({hasText:'tiến trình local'}).waitFor()
  assert.doesNotMatch(await dialog(page).innerText(),/Không có file cần|Không còn dữ liệu cần/)
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).count(),0)
})


for(const mode of ['exec-partial','exec-failed','exec-partial-pending']) test('terminal evidence controls UI lock: '+mode,async t=>{
  const {page,posts}=await setup(t,mode);await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByText(/Trạng thái đã lưu:/).waitFor()
  const pending=await page.evaluate(()=>localStorage.getItem('production.intermediate-cleanup.pending.v1'))
  if(mode==='exec-partial-pending') {
    assert.ok(pending)
    assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận thử lại các file lỗi',exact:true}).count(),0)
    assert.equal(await dialog(page).getByText(/Bạn có thể đóng và chọn job khác/).count(),0)
  } else {
    assert.equal(pending,null)
    await dialog(page).getByText(/Bạn có thể đóng và chọn job khác/).waitFor()
    assert.doesNotMatch(await dialog(page).innerText(),/Xóa & Dọn dẹp đã hoàn tất/)
    await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
    await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
    await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).waitFor()
  }
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  assert.equal(posts.filter(p=>p.path.endsWith('/retry')).length,0)
})

test('ambiguous explicit retry loses old retry authority, locks and only reconciles with GET',async t=>{
  const {page,posts}=await setup(t,'exec-partial-unknown');await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByRole('checkbox').check()
  await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).click()
  await dialog(page).getByRole('alert').waitFor()
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận thử lại các file lỗi',exact:true}).count(),0)
  assert.ok(await page.evaluate(()=>localStorage.getItem('production.intermediate-cleanup.pending.v1')))
  await dialog(page).getByRole('button',{name:'Đọc biên lai (không xóa thêm)',exact:true}).click()
  await dialog(page).getByText(/Trạng thái đã lưu: EXECUTING/).waitFor()
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận thử lại các file lỗi',exact:true}).count(),0)
  assert.equal(posts.filter(p=>p.path.endsWith('/retry')).length,1)
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
})


test('one member automatically expands entire batch and one confirmation executes exact preview',async t=>{
  const {page,posts}=await setup(t,'exec-expand');await cleanup(page);await selectedPreview(page)
  await dialog(page).getByRole('alert').filter({hasText:'Chọn một job sẽ xóa toàn bộ lô'}).waitFor()
  assert.equal(await dialog(page).locator('dl div').filter({hasText:'Job trong phạm vi'}).locator('dd').innerText(),'3')
  assert.equal(await dialog(page).getByRole('button',{name:'Tiếp tục Xóa & Dọn dẹp',exact:true}).count(),0)
  await confirmCleanup(page)
  await dialog(page).getByText(/Xóa & Dọn dẹp đã hoàn tất/).waitFor()
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,1)
  assert.deepEqual(posts.filter(p=>p.body.preview_fingerprint)[0].body.scope.job_ids,[ids[1]])
})

test('UNKNOWN protects only overlapping scope, independent deletion works without discarding first receipt',async t=>{
  const {page,posts}=await setup(t,'exec-independent');await cleanup(page);await selectedPreview(page);await confirmCleanup(page)
  await dialog(page).getByRole('alert').waitFor()
  const original=await page.evaluate(()=>JSON.parse(localStorage.getItem('production.intermediate-cleanup.pending.v1'))[0])
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await dialog(page).getByRole('button',{name:'Đọc biên lai (không xóa thêm)',exact:true}).waitFor()
  assert.equal(await dialog(page).getByRole('button',{name:'Xác nhận Xóa & Dọn dẹp',exact:true}).count(),0)
  await dialog(page).getByRole('button',{name:'Đóng',exact:true}).click()
  await page.getByLabel('Chọn dọn Completed',{exact:true}).uncheck()
  await page.getByLabel('Chọn dọn Draft',{exact:true}).check()
  await page.getByRole('button',{name:'Xem trước 1 job đã chọn',exact:true}).click()
  await confirmCleanup(page)
  await dialog(page).getByText(/Xóa & Dọn dẹp đã hoàn tất/).waitFor()
  const pending=await page.evaluate(()=>JSON.parse(localStorage.getItem('production.intermediate-cleanup.pending.v1')))
  assert.deepEqual(pending,[original])
  assert.equal(posts.filter(p=>p.path.endsWith('/execute')).length,2)
})
