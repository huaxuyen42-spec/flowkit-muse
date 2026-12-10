const {test}=require('node:test'); const assert=require('node:assert/strict'); const fs=require('node:fs'); const ts=require('typescript');
require.extensions['.ts']=(m,f)=>m._compile(ts.transpileModule(fs.readFileSync(f,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2023}}).outputText,f);
const {downloadItems,runDownloads}=require('../src/production/bulkFinalDownloadHelpers.ts');
const job=(id)=>({id,name:'same/name',final_video:{id:'asset-'+id,job_id:id,kind:'FINAL_VIDEO',status:'COMPLETED',download_status:'COMPLETED',file_url:'/api/production/assets/asset-'+id+'/file'}});
test('only current final assets owned by supplied batch jobs, no external URL',()=>{const a=job('a'),b=job('b'),bad=job('c');bad.final_video.job_id='other';const pending=job('d');pending.final_video.status='PROCESSING';const external=job('e');external.final_video.file_url='https://example.com/file';assert.equal(downloadItems([a,b,bad,pending,external]).length,2);assert.deepEqual(downloadItems([]),[]);assert.equal(downloadItems([a,a]).length,1);assert.notEqual(downloadItems([a,b])[0].name,downloadItems([a,b])[1].name);assert.ok(!downloadItems([a])[0].name.includes('/'));});
test('sequential, one failed GET does not retry or prevent remaining downloads',async()=>{const calls=[],states=[];await runDownloads([{name:'a'},{name:'b'},{name:'c'}],()=>false,async i=>{calls.push(i.name);if(i.name==='b')throw Error('404')},(...s)=>states.push(s));assert.deepEqual(calls,['a','b','c']);assert.deepEqual(states.at(-1),[2,1,0]);});
test('cancel skips remaining without sending them',async()=>{let stop=false;const calls=[],states=[];await runDownloads([{name:'a'},{name:'b'}],()=>stop,async i=>{calls.push(i.name);stop=true},(...s)=>states.push(s));assert.deepEqual(calls,['a']);assert.deepEqual(states.at(-1),[1,0,1]);});
test('component uses GET streaming, duplicate-name probe, explicit action and no writes to API',()=>{const s=fs.readFileSync(require('node:path').join(__dirname,'../src/production/BulkFinalDownload.tsx'),'utf8');const shared=fs.readFileSync(require('node:path').join(__dirname,'../src/production/saveFinalDownload.ts'),'utf8');assert.match(shared,/method: 'GET'/);assert.match(shared,/body.getReader\(\)/);assert.match(shared,/await writable.write\(chunk\)/);assert.match(shared,/folder.getFileHandle\(name\)/);assert.match(s,/lock.current/);assert.doesNotMatch(s,/POST|PATCH|DELETE|finalize|regenerate/);});

test('retry button shows the failed video and retries only that video', async () => {
  const path = require('node:path')
  const vm = require('node:vm')
  const saver = require('../src/production/saveFinalDownload.ts')
  const source = fs.readFileSync(path.join(__dirname, '../src/production/BulkFinalDownload.tsx'), 'utf8')
  const { outputText } = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2023, jsx: ts.JsxEmit.ReactJSX,
  } })
  const state = [], refs = [], calls = []
  let stateIndex = 0, refIndex = 0, failOnce = true
  const jsx = (type, props) => ({ type, props })
  const react = {
    useState(initial) {
      const i = stateIndex++
      if (!(i in state)) state[i] = initial
      return [state[i], value => { state[i] = value }]
    },
    useRef(initial) { return refs[refIndex++] ||= { current: initial } },
    useEffect(effect) { if (!refs.loaded) { refs.loaded = true; effect() } },
  }
  const module = { exports: {} }
  const folder = { name: 'test' }
  const imports = {
    react,
    'react/jsx-runtime': { jsx, jsxs: jsx },
    '../components/ui/button': { Button: 'Button' },
    'lucide-react': {},
    './bulkFinalDownload.css': {},
    './bulkFinalDownloadHelpers': { downloadItems, runDownloads },
    './downloadFolder': { folderStore: async () => folder, writableFolder: async f => f },
    './saveFinalDownload': { ...saver, async saveFinalDownload(item, destination) {
      calls.push(item.label)
      assert.equal(destination, folder)
      if (item.label === 'Den 3 - 25' && failOnce) {
        failOnce = false
        throw new saver.FinalDownloadError('Đóng file', new DOMException('Lỗi thiết bị', 'AbortError'))
      }
    } },
  }
  vm.runInNewContext(outputText, { module, exports: module.exports, require: name => imports[name],
    window: { showDirectoryPicker() {}, addEventListener() {} } })
  const jobs = ['24', '25', '26'].map(id => ({ ...job(id), name: `Den 3 - ${id}` }))
  const walk = node => Array.isArray(node) ? node.flatMap(walk)
    : node && typeof node === 'object' ? [node, ...walk(node.props.children)] : []
  const text = node => Array.isArray(node) ? node.map(text).join('')
    : node && typeof node === 'object' ? text(node.props.children) : String(node ?? '')
  const render = () => {
    stateIndex = refIndex = 0
    return walk(module.exports.BulkFinalDownload({ jobs }))
  }
  const button = label => render().find(node => node.type === 'Button' && text(node).startsWith(label))
  const settle = () => new Promise(resolve => setImmediate(resolve))

  render(); await settle()
  button('Tải tất cả Final MP4').props.onClick(); await settle()
  assert.deepEqual(calls, ['Den 3 - 24', 'Den 3 - 25', 'Den 3 - 26'])
  assert.ok(render().some(node => node.type === 'li' && text(node) === 'Den 3 - 25 — Đóng file — AbortError: Lỗi thiết bị'))
  button('Tải lại các video lỗi (1)').props.onClick(); await settle()
  assert.deepEqual(calls, ['Den 3 - 24', 'Den 3 - 25', 'Den 3 - 26', 'Den 3 - 25'])
  assert.equal(button('Tải lại các video lỗi'), undefined)
})
