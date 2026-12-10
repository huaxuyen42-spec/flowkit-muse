const {test}=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');const ts=require('typescript');
require.extensions['.ts']=(m,f)=>m._compile(ts.transpileModule(fs.readFileSync(f,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText,f);
const {folderStore,chooseFolder,writableFolder}=require('../src/production/downloadFolder.ts');
test('global IndexedDB key persists across readers and replacement; cancellation preserves old handle',async()=>{
 const data=new Map();global.indexedDB={open(){const open={};queueMicrotask(()=>{open.result={close(){},transaction(name,mode){const tx={};tx.objectStore=()=>({put(v,k){data.set(k,v);queueMicrotask(()=>tx.oncomplete());return {}},get(k){const req={result:data.get(k)};queueMicrotask(()=>tx.oncomplete());return req}});return tx}};open.onsuccess()});return open}};
 const a={name:'A'},b={name:'B'};await chooseFolder(async()=>a);assert.deepEqual(await folderStore(),a);assert.deepEqual(await folderStore(),a);
 await chooseFolder(async()=>b);assert.deepEqual(await folderStore(),b);await assert.rejects(chooseFolder(async()=>{throw new DOMException('cancel','AbortError')}));assert.deepEqual(await folderStore(),b);assert.equal(data.size,1);
});
test('granted permission does not prompt; prompt requests once; denied and missing stop',async()=>{let calls=0;const f={queryPermission:async()=> 'granted',requestPermission:async()=>{calls++;return 'granted'}};assert.equal(await writableFolder(f),f);assert.equal(calls,0);f.queryPermission=async()=> 'prompt';await writableFolder(f);assert.equal(calls,1);f.requestPermission=async()=> 'denied';await assert.rejects(writableFolder(f),/quyền ghi/);await assert.rejects(writableFolder(undefined),/chọn thư mục/);});
test('download handler never opens picker; selection is independent and UI has spacing',()=>{const s=fs.readFileSync(require('node:path').join(__dirname,'../src/production/BulkFinalDownload.tsx'),'utf8');const start=s.slice(s.indexOf('async function start()'),s.indexOf('  return <div'));assert.doesNotMatch(start,/showDirectoryPicker|picker.call|chooseFolder/);assert.match(start,/writableFolder/);assert.match(s,/BroadcastChannel/);assert.match(s,/gap: 10/);assert.doesNotMatch(s,/localStorage|method: 'POST'/);});

test('a synchronous IndexedDB write failure rejects selection and releases the connection', async () => {
  const open = {};
  const error = new DOMException('Cannot store handle', 'DataCloneError');
  let closed = false;
  global.indexedDB = { open: () => open };
  const saving = folderStore({ name: 'MP4' });
  open.result = {
    close() { closed = true; },
    transaction() {
      return { objectStore: () => ({ put() { throw error; } }) };
    },
  };

  assert.doesNotThrow(() => open.onsuccess());
  await assert.rejects(saving, error);
  assert.equal(closed, true);
});
