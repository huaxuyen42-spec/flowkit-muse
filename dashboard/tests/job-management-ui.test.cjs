const test = require('node:test')
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
const origin = process.env.UI_TEST_URL || 'http://127.0.0.1:4177'

async function setup(t, options = {}) {
  const browser = await chromium.launch({channel:'chrome',headless:true})
  t.after(()=>browser.close())
  const context = await browser.newContext({viewport:{width: options.narrow ? 390 : 1500,height:900},serviceWorkers:'block'})
  await context.routeWebSocket('**/*',()=>{})
  let row = {id:'job',name:'Video thử nghiệm',status:options.status || 'DRAFT',current_stage:'DRAFT',archived_at:options.archived ? 'now' : null,created_at:'2026-10-01T00:00:00Z',clips:[{status:'PENDING'}],references:[],attempts:[],assets:[],flowkit_project_id:'project',material:'realistic'}
  const writes=[], external=[], errors=[]
  let release
  const gate = options.hold ? new Promise(resolve=>{release=resolve}) : Promise.resolve()
  t.after(()=>release?.())
  const snapshot = () => ({job_id:'job',name:row.name,status:row.status,archived:!!row.archived_at,batch_linked:!!options.batch,
    can_delete:row.status==='DRAFT' && !options.batch,delete_reason: options.batch ? 'Job thuộc Auto Batch; không thể xóa riêng.' : row.status==='DRAFT' ? null : 'Job đã có kết quả, không thể xóa.',
    can_archive:['COMPLETED','FAILED'].includes(row.status)&&!row.archived_at,can_restore:['COMPLETED','FAILED'].includes(row.status)&&!!row.archived_at,revision:'verified-revision'})
  await context.route('**/*',async route=>{
    const req=route.request(), url=new URL(req.url()), p=url.pathname
    if(url.origin!==origin) {external.push(url.origin);return route.abort()}
    if(!p.startsWith('/api/')&&p!=='/health'&&p!=='/ws')return route.continue()
    const send=json=>route.fulfill({json})
    if(req.method()!=='GET') {
      writes.push({path:p,method:req.method(),revision:url.searchParams.get('expected_revision')})
      assert.ok(p==='/api/production/jobs/job'||p==='/api/production/jobs/job/archive','no execution or generation request')
      await gate
      if(options.result==='409')return route.fulfill({status:409,json:{detail:'Job đã đổi trạng thái; không thể xóa.'}})
      if(options.result==='unknown')return route.abort()
      if(p.endsWith('/archive')) row={...row,archived_at:req.method()==='POST'?'now':null}
      else row=null
      if(options.result==='lost-success')return route.abort()
      if(p.endsWith('/archive'))return send(row)
      return route.fulfill({status:204})
    }
    if(p==='/api/production/jobs')return send(row && (url.searchParams.get('status')==='ARCHIVED'?!!row.archived_at:!row.archived_at)?[row]:[])
    if(p==='/api/production/jobs/job/management')return row ? send(snapshot()) : route.fulfill({status:404,json:{detail:'Production job not found.'}})
    if(p==='/api/production/jobs/job')return row ? send(row) : route.fulfill({status:404})
    if(p==='/api/production/input-batches')return send(options.batch?[{id:'plan',name:'Lô an toàn',items:[{job_id:'job'}]}]:[])
    if(p==='/api/production/batches/eligible')return send({count:0,job_ids:[]})
    if(p.endsWith('/delivery'))return send({eligible:false,delivery:null})
    if(p==='/health'||p.endsWith('/status'))return send({extension_connected:true,ws:{flow_url_supported:true},workers:[]})
    return send([])
  })
  const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message))
  await page.goto(origin+'/production')
  await page.getByRole('heading',{name:'Sản xuất video',exact:true}).waitFor()
  if(options.archived) await page.getByLabel('Trạng thái',{exact:true}).selectOption('ARCHIVED')
  await page.locator('.management-job').waitFor()
  t.after(()=>{assert.deepEqual(errors,[]);assert.deepEqual(external,[])})
  const open=async()=>{
    await page.locator('.job-management-trigger').click()
    await page.getByRole('dialog').waitFor()
    await page.getByRole('dialog').getByText('Thuộc lô:',{exact:false}).waitFor()
  }
  return {page,writes,open,release:()=>release?.(), getRow:()=>row}
}

test('delete confirmation: named draft, no batch, cancel/Esc safe, focus restored, cards and narrow layout',async t=>{
  const {page,writes,open}=await setup(t,{narrow:true})
  await page.getByRole('button',{name:'Thẻ',exact:true}).click()
  await open()
  const dialog=page.getByRole('dialog')
  assert.match(await dialog.innerText(),/Video thử nghiệm.*Trạng thái: Nháp.*Thuộc lô: Không.*Không thể hoàn tác/s)
  const box=await dialog.boundingBox();assert.ok(box.x>=0&&box.x+box.width<=391)
  await dialog.getByRole('button',{name:'Hủy',exact:true}).click()
  assert.deepEqual(writes,[])
  await open();await page.keyboard.press('Escape');await dialog.waitFor({state:'hidden'})
  assert.equal(await page.locator('.job-management-trigger').evaluate(el=>el===document.activeElement),true)
  assert.deepEqual(writes,[])
})

test('pristine delete: explicit confirmation, correct revision, one pending request, refresh removes row',async t=>{
  const {page,writes,open,release}=await setup(t,{hold:true})
  await open()
  const dialog=page.getByRole('dialog')
  await dialog.getByRole('button',{name:'Xóa job',exact:true}).evaluate(el=>{el.click();el.click()})
  await page.waitForFunction(()=>document.querySelector('[role="dialog"]').textContent.includes('Kết quả yêu cầu trước'))
  await page.keyboard.press('Escape');assert.equal(await dialog.count(),1)
  assert.equal(await dialog.getByRole('button',{name:'Đóng',exact:true}).isDisabled(),true)
  assert.equal(writes.length,1);assert.equal(writes[0].revision,'verified-revision')
  release();await page.getByRole('status').filter({hasText:'Đã xóa job nháp'}).waitFor()
  await page.locator('.management-job').waitFor({state:'hidden'})
  assert.equal(writes.length,1)
})

for(const status of ['COMPLETED','FAILED'])test(`archive ${status}, archived view, restore preserve job and do not execute`,async t=>{
  const {page,writes,open,getRow}=await setup(t,{status})
  await open();assert.match(await page.getByRole('dialog').innerText(),/giữ nguyên video, dữ liệu/)
  await page.getByRole('dialog').getByRole('button',{name:'Lưu trữ',exact:true}).click()
  await page.getByRole('status').filter({hasText:'Đã lưu trữ job'}).waitFor()
  await page.getByLabel('Trạng thái',{exact:true}).selectOption('ARCHIVED')
  await page.getByRole('button',{name:'Khôi phục: Video thử nghiệm',exact:true}).waitFor()
  await open();await page.getByRole('dialog').getByRole('button',{name:'Khôi phục',exact:true}).click()
  await page.getByRole('status').filter({hasText:'Đã khôi phục job'}).waitFor()
  assert.equal(getRow().archived_at,null);assert.equal(getRow().status,status)
  assert.deepEqual(writes.map(w=>w.method),['POST','DELETE'])
})

for(const options of [{batch:true},{status:'GENERATING_CLIPS'}])test(`ineligible job: ${JSON.stringify(options)} has explanation and no delete/archive`,async t=>{
  const {page,writes,open}=await setup(t,options);await open()
  const dialog=page.getByRole('dialog')
  assert.equal(await dialog.getByRole('button',{name:'Xóa job',exact:true}).count(),0)
  assert.equal(await dialog.getByRole('button',{name:'Lưu trữ',exact:true}).count(),0)
  assert.match(await dialog.innerText(),options.batch?/không thể xóa riêng/:/chưa có thao tác an toàn/)
  assert.deepEqual(writes,[])
})

for(const result of ['409','unknown','lost-success'])test(`delete ${result}: explicit rejection or durable unknown; read-only reconciliation never replays`,async t=>{
  const {page,writes,open}=await setup(t,{result})
  await open();await page.getByRole('dialog').getByRole('button',{name:'Xóa job',exact:true}).click()
  await page.getByRole('dialog').getByRole('alert').filter({hasText:result==='409'?'Job đã đổi trạng thái':'Chưa xác định được kết quả'}).waitFor()
  assert.equal(writes.length,1)
  if(result==='409') {
    assert.equal(await page.evaluate(()=>localStorage.getItem('flowkit.production.management.pending.v1.job')),null)
    assert.equal(await page.getByRole('dialog').getByRole('button',{name:'Xóa job',exact:true}).count(),0)
  } else {
    if(result==='unknown') {
      await page.reload();await open()
      assert.equal(await page.getByRole('dialog').getByRole('button',{name:'Xóa job',exact:true}).count(),0)
    }
    await page.getByRole('dialog').getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
    if(result==='lost-success')await page.getByRole('status').filter({hasText:'Agent xác nhận job không còn tồn tại'}).waitFor()
    else {
      await page.getByRole('dialog').getByText('Thuộc lô:',{exact:false}).waitFor()
      assert.match(await page.getByRole('dialog').innerText(),/Kết quả yêu cầu trước chưa được xác minh/)
    }
    assert.equal(writes.length,1)
  }
})


for(const archived of [false,true])test(`lost ${archived?'restore':'archive'} response reconciles by GET only`,async t=>{
  const {page,writes,open}=await setup(t,{status:'COMPLETED',archived,result:'lost-success'})
  await open()
  await page.getByRole('dialog').getByRole('button',{name:archived?'Khôi phục':'Lưu trữ',exact:true}).click()
  await page.getByRole('dialog').getByRole('alert').filter({hasText:'Chưa xác định được kết quả'}).waitFor()
  await page.getByRole('dialog').getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
  await page.getByRole('status').filter({hasText:archived?'Agent xác nhận job đã khôi phục':'Agent xác nhận job đã lưu trữ'}).waitFor()
  assert.equal(writes.length,1)
})


test('generic route 404 cannot resolve an unknown delete as success',async t=>{
  const {page,writes,open}=await setup(t,{result:'unknown'})
  await open();await page.getByRole('dialog').getByRole('button',{name:'Xóa job',exact:true}).click()
  await page.getByRole('dialog').getByRole('alert').filter({hasText:'Chưa xác định được kết quả'}).waitFor()
  await page.route('**/api/production/jobs/job/management',route=>route.fulfill({status:404,json:{detail:'Not Found'}}))
  await page.getByRole('dialog').getByRole('button',{name:'Làm mới trạng thái',exact:true}).click()
  await page.getByRole('dialog').getByRole('alert').filter({hasText:'Chưa xác minh được trạng thái'}).waitFor()
  assert.equal(await page.evaluate(()=>localStorage.getItem('flowkit.production.management.pending.v1.job')),'delete')
  assert.equal(writes.length,1)
  assert.equal(await page.getByRole('dialog').getByRole('button',{name:'Xóa job',exact:true}).count(),0)
})
