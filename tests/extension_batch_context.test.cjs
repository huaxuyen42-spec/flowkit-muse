const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const { captchaPage } = require('./helpers/extension_captcha.cjs');

const source = fs.readFileSync(path.join(__dirname, '..', 'extension', 'background.js'), 'utf8');
const PROJECT = '10000000-0000-4000-8000-000000000001';
const OTHER = '20000000-0000-4000-8000-000000000002';
const UUID = '11111111-2222-4333-8444-555555555555';
const projectUrl = (prefix = '/u/1', project = PROJECT) => `https://flow.google.com${prefix}/project/${project}`;
const tab = (id, url = projectUrl(), extra = {}) => ({ id, url, discarded: false, ...extra });
const context = project => [null, 22, null, null, null, project, null, null, null, null, ['__CAPTCHA__', 1]];

function command(rpcid = 'maseQ', project = PROJECT) {
  let inner;
  if (rpcid === 'maseQ') inner = [context(project), 'fixture-image', 'image/jpeg', 1, null, null, null, null, 'ref.jpg', null, UUID, UUID];
  if (rpcid === 'ogiZ0b') inner = [null, [[null, null, null, 42, 2, 'NARWHAL', null, context(project), [[['go']]]]], 1, context(project), [UUID]];
  if (rpcid === 'Z9cAtf') inner = [[[null, null, null, 42, 2, 'BELUGA', null, context(project), [[['go']]]]], null, context(project), [UUID]];
  if (['eb1hJf', 'YhhmEf'].includes(rpcid)) inner = [[[[null, null, [[['go']]]], 'model', 1]], context(project), [UUID, 2]];
  if (rpcid === 'MZZa6b') inner = [[[[null, null, [[['go']]]], [[null, UUID]], 'macaron_cookie_r2v_10s', 1, null, [null, null, null, null, UUID, UUID]]], context(project), [UUID, 1]];
  if (rpcid === 'Zzl0ze') inner = [`projects/${project}`, null, null, null, [1]];
  if (rpcid === 'as29s') inner = [project]; // This UUID is a MEDIA id, not a project.
  if (rpcid === 'jwpduf') inner = [null, null, [[project]]]; // Operation id.
  return { id: 'test-command', rpcid, freq: JSON.stringify([[[rpcid, JSON.stringify(inner), null, 'generic']]]),
    ...(!['Zzl0ze', 'as29s', 'jwpduf'].includes(rpcid) ? { captchaAction: 'IMAGE_GENERATION' } : {}) };
}

// Execute the real service worker and real injected fetch function. Only Chrome,
// time and network boundaries are faked. There is no browser or Google request.
function harness(initialTabs, options = {}) {
  const tabs = new Map(initialTabs.map(t => [t.id, { ...t }]));
  const captchaPages = new Map();
  const calls = { captcha: [], fetch: [], scripts: [], created: [], reload: [], logs: [], writes: [], messages: [], bridge: [], ws: [] };
  const event = () => ({ addListener() {} });
  class FakeWebSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    constructor() { this.readyState = 0; }
    send(body) { calls.ws.push(JSON.parse(body)); }
  }
  const chrome = {
    action: { setBadgeBackgroundColor() {}, setBadgeText() {} },
    alarms: { clear() {}, create() {}, onAlarm: event() },
    runtime: { getManifest: () => ({ version: 'test', host_permissions: ['https://flow.google.com/*'] }),
      onInstalled: event(), onStartup: event(), onMessage: event(),
      sendMessage: async msg => { calls.messages.push(JSON.stringify(msg)); } },
    storage: { local: { get: async () => ({}), set: async data => { calls.writes.push(JSON.stringify(data)); } } },
    webRequest: { onBeforeSendHeaders: event() },
    tabs: {
      query: async () => [...tabs.values()].map(t => ({ ...t })),
      get: async id => {
        if (!tabs.has(id)) throw new Error('No tab with id');
        return { ...tabs.get(id), ...(options.getUrl ? { url: options.getUrl } : {}) };
      },
      create: async ({ url }) => {
        calls.created.push(url);
        const t = tab(99, url); tabs.set(99, t); return t;
      },
      reload: async id => { calls.reload.push(id); tabs.get(id).discarded = false; },
      remove: async id => { tabs.delete(id); },
      update: async () => {},
      sendMessage: async (id, msg) => {
        calls.captcha.push({ id, msg });
        if (options.realCaptcha) {
          if (!captchaPages.has(id)) captchaPages.set(id, captchaPage({ mode: options.captchaMode, label: String(id) }));
          const result = await captchaPages.get(id).request(msg.requestId, msg.pageAction);
          if (options.afterCaptcha) options.afterCaptcha(tabs, id);
          return result;
        }
        if (options.afterCaptcha) options.afterCaptcha(tabs, id);
        return options.captchaError ? { error: 'NO_TOKEN' } : { token: `fixture-captcha-${id}` };
      },
    },
    scripting: { executeScript: async spec => {
      calls.scripts.push({ tabId: spec.target.tabId, world: spec.world, files: spec.files });
      if (spec.files) return [];
      const id = spec.target.tabId;
      const selected = tabs.get(id);
      const page = vm.createContext({ URLSearchParams, URL,
        location: new URL(selected.url),
        WIZ_global_data: { SNlM0e: options.noAt ? '' : `fixture-at-${id}`, FdrFJe: `fixture-sid-${id}`, cfb2h: 'fixture-build' },
        __args: spec.args,
        fetch: async (url, init) => {
          if (options.fetchError) throw new Error('synthetic-private-exception');
          calls.fetch.push({ tabId: id, url: new URL(url, selected.url), init });
          return { status: options.status || 200, text: async () => options.response || 'fixture-response' };
        },
      });
      return [{ result: await vm.runInContext(`(${spec.func.toString()})(...__args)`, page) }];
    } },
  };
  const worker = vm.createContext({ URL, URLSearchParams, WebSocket: FakeWebSocket, chrome,
    console: { log: (...args) => calls.logs.push(args.join(' ')), error: (...args) => calls.logs.push(args.join(' ')), warn: (...args) => calls.logs.push(args.join(' ')) },
    navigator: { userAgent: 'OfflineTest' },
    fetch: async (url, init) => {
      assert.ok(url.endsWith('/api/ext/callback'), 'Only offline callback fixture is allowed');
      calls.bridge.push(JSON.parse(init.body));
      if (options.callbackRejected) return { ok: false, status: 503 };
      return { ok: true, json: async () => ({ ok: true }) };
    },
    clearInterval() {}, clearTimeout() {}, setInterval() { return 1; },
    setTimeout(fn, delay) { if (delay < 30000) queueMicrotask(fn); return 1; },
  });
  worker.importScripts = name => {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'extension', name), 'utf8'), worker);
    if (name !== 'endpoints.js') return;
    if (options.endpoints) worker.FLOW_ENDPOINTS = options.endpoints;
    else if (options.explicitStaging) worker.FLOW_ENDPOINTS = {
      ws: options.productionPorts ? 'ws://127.0.0.1:9222' : 'ws://127.0.0.1:19222',
      http: options.productionPorts ? 'http://127.0.0.1:8100' : 'http://127.0.0.1:18100',
      phasedLiveExplicitTab: 'ACCOUNT_UNVERIFIED_ACCEPTED',
    };
  };
  vm.runInContext(source, worker, { filename: 'background.js' });
  const connection = value => { worker.__connection = value; vm.runInContext('flowConnectionId = __connection', worker); };
  if (options.connection) connection(options.connection);
  return { calls, tabs, captchaPages, run: cmd => worker.runBatchRpc(cmd),
    connection, list: () => worker.listFlowTabs(),
    openSocket: () => vm.runInContext('ws = new WebSocket(); ws.readyState = WebSocket.OPEN;', worker),
    handle: cmd => worker.handleBatchRpc({ id: cmd.id, params: cmd }) };
}

const CONNECTION = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';
const binding = (extra = {}) => ({ project_id: PROJECT, account_path: '/u/1', tab_id: 2, connection_id: CONNECTION, ...extra });

test('image callback rejection forwards the result without another Flow request', async () => {
  const response = 'fixture image response from the original request';
  const h = harness([tab(2)], { connection: CONNECTION, response, callbackRejected: true });
  h.openSocket();
  await h.handle({ ...command('Z9cAtf'), flowTarget: binding() });
  assert.equal(h.calls.fetch.length, 1);
  assert.equal(h.calls.captcha.length, 1);
  assert.equal(h.calls.bridge.length, 1);
  assert.equal(h.calls.bridge[0].data, response);
  assert.deepEqual(h.calls.ws, h.calls.bridge);
});
const endpoints = (ws, http, token = true) => ({
  ws, http, ...(token ? {
    [ws === 'ws://127.0.0.1:9222' ? 'prodExplicitTab' : 'phasedLiveExplicitTab']: 'ACCOUNT_UNVERIFIED_ACCEPTED',
  } : {}),
});
const STAGING = endpoints('ws://127.0.0.1:19222', 'http://127.0.0.1:18100');
const PRODUCTION = endpoints('ws://127.0.0.1:9222', 'http://127.0.0.1:8100');

test('account-unverified discovery needs the packaged token on a pinned runtime pair', async () => {
  const cases = [
    [undefined, 2],                                                // packaged default: Production pair + token
    [STAGING, 2],
    [PRODUCTION, 2],
    [endpoints('ws://127.0.0.1:9222', 'http://127.0.0.1:8100', false), 1],
    [endpoints('ws://127.0.0.1:19222', 'http://127.0.0.1:18100', false), 1],
    [endpoints('ws://127.0.0.1:19222', 'http://127.0.0.1:8100'), 1],  // mixed pair is never pinned
    [endpoints('ws://127.0.0.1:9333', 'http://127.0.0.1:8200'), 1],    // other loopback port
  ];
  for (const [config, expected] of cases) {
    const h = harness([tab(1, projectUrl('')), tab(2)], {endpoints: config, connection: CONNECTION});
    const rows = await h.list();
    assert.equal(rows.length, expected, JSON.stringify(config));
    if (expected === 2) {
      assert.equal(rows[0].binding.account_path, '');
      assert.equal(rows[0].binding.selected_url, projectUrl(''));
      assert.equal(rows[1].binding.account_path, '/u/1');
    }
    assert.equal(h.calls.fetch.length + h.calls.captcha.length + h.calls.created.length, 0);
  }
});

test('production account-unverified tab dispatches only the exact bound tab', async () => {
  const h = harness([tab(1, projectUrl('')), tab(2, projectUrl(''))], {endpoints: PRODUCTION, connection: CONNECTION});
  const target = (await h.list())[1].binding;
  assert.equal(target.account_path, '');
  await h.run({...command('Zzl0ze'), flowTarget: target});
  assert.deepEqual(h.calls.fetch.map(call => call.tabId), [2]);
  assert.equal(h.calls.created.length, 0);
  h.tabs.get(2).url += '?authuser=1';                 // same project, different exact URL
  assert.equal((await h.run({...command('Zzl0ze'), flowTarget: target})).error, 'FLOW_TARGET_TAB_MISMATCH');
  assert.equal(h.calls.fetch.length, 1);
});

test('Flow URL variants: /u/N/, /project/<uuid>, trailing slash accepted; query/hash/subpath/leading-zero rejected', async () => {
  const h = harness([
    tab(1, `https://flow.google.com/u/0/project/${PROJECT}`),
    tab(2, `https://flow.google.com/u/12/project/${OTHER}/`),
    tab(3, `https://flow.google.com/project/${PROJECT}`),
    tab(4, `https://flow.google.com/project/${OTHER.toUpperCase()}/`),
    tab(5, `https://flow.google.com/project/${PROJECT}?authuser=1`),
    tab(6, `https://flow.google.com/project/${PROJECT}#sec`),
    tab(7, `https://flow.google.com/project/${PROJECT}/edit`),
    tab(8, `https://flow.google.com/u/01/project/${PROJECT}`),
    tab(9, 'https://flow.google.com/u/0/'),
  ], { endpoints: PRODUCTION, connection: CONNECTION });
  const tabs = await h.list();
  assert.deepEqual(Array.from(tabs, t => [t.binding.tab_id, t.binding.account_path, t.binding.project_id, t.binding.selected_url || '']), [
    [1, '/u/0', PROJECT, ''],
    [2, '/u/12', OTHER, ''],
    [3, '', PROJECT, `https://flow.google.com/project/${PROJECT}`],
    [4, '', OTHER, `https://flow.google.com/project/${OTHER}`],
  ]);
  const slashTarget = tabs[3].binding;
  const ok = await h.run({ ...command('Zzl0ze', OTHER), flowTarget: slashTarget });
  assert.equal(ok.error, undefined);
  assert.equal(h.calls.fetch[0].tabId, 4);
  h.tabs.get(4).url += '?authuser=2';
  const bad = await h.run({ ...command('Zzl0ze', OTHER), flowTarget: slashTarget });
  assert.equal(bad.error, 'FLOW_TARGET_TAB_MISMATCH');
});

for (const change of ['none', 'closed', 'project', 'account', 'connection', 'query']) {
  test(`explicit staging exact tab, no fallback: ${change}`, async () => {
    const h = harness([tab(1, projectUrl('')), tab(2, projectUrl(''))], {explicitStaging: true, connection: CONNECTION});
    const target = (await h.list())[1].binding;
    if (change === 'closed') h.tabs.delete(2);
    if (change === 'project') h.tabs.get(2).url = projectUrl('', OTHER);
    if (change === 'account') h.tabs.get(2).url = projectUrl('/u/0');
    if (change === 'connection') h.connection(OTHER);
    if (change === 'query') h.tabs.get(2).url += '?authuser=1';
    const result = await h.run({...command('Zzl0ze'), flowTarget: target});
    assert.equal(h.calls.fetch.length, change === 'none' ? 1 : 0);
    if (change === 'none') assert.equal(h.calls.fetch[0].tabId, 2);
    else assert.match(result.error, /^FLOW_TARGET_/);
    assert.equal(h.calls.created.length, 0);
  });
}

test('discovery returns explicit account/project tabs with session identity, without network or tab mutations', async () => {
  const h = harness([tab(1, projectUrl('/u/0'), {title: 'Project Zero'}), tab(2), tab(3, projectUrl('/u/12', OTHER)),
    tab(4, 'https://flow.google.com/u/1/'), tab(5, projectUrl('')), tab(6, 'https://example.test/u/1/project/' + PROJECT),
    tab(7, projectUrl(), {pendingUrl: projectUrl('/u/0')}), tab(8, 'https://flow.google.com/u/1/project/not-a-uuid')],
    {endpoints: endpoints('ws://127.0.0.1:9222', 'http://127.0.0.1:8100', false), connection: CONNECTION});
  const result = await h.list();
  assert.deepEqual(Array.from(result, row => row.binding.tab_id), [1, 2, 3]);
  assert.deepEqual(Array.from(result, row => row.binding.account_path), ['/u/0', '/u/1', '/u/12']);
  assert.equal(result[0].name, 'Project Zero');
  assert.equal(result[2].binding.project_id, OTHER);
  assert.ok(result.every(row => row.binding.connection_id === CONNECTION));
  assert.equal(h.calls.fetch.length + h.calls.captcha.length + h.calls.created.length + h.calls.reload.length, 0);
  h.connection(null); assert.equal((await h.list()).length, 0);
});

for (const rpc of ['maseQ', 'ogiZ0b', 'Z9cAtf', 'eb1hJf', 'MZZa6b', 'Zzl0ze', 'as29s', 'jwpduf']) {
  test(`${rpc}: binding selects B once despite A having same UUID in a different account`, async () => {
    const h = harness([tab(1, projectUrl('/u/0')), tab(2), tab(3, projectUrl('/u/1', OTHER))], {connection: CONNECTION});
    await h.handle({...command(rpc), flowTarget: binding()});
    assert.deepEqual(h.calls.fetch.map(call => call.tabId), [2]);
    assert.equal(h.calls.fetch[0].url.pathname, '/u/1/_/AiSandboxAngularFrontend/data/batchexecute');
    assert.equal(h.calls.created.length + h.calls.reload.length, 0);
  });
  test(`${rpc}: B closed, A with same UUID remains, STOP before captcha or submit`, async () => {
    const h = harness([tab(1, projectUrl('/u/0')), tab(2)], {connection: CONNECTION});
    h.tabs.delete(2);
    assert.equal((await h.run({...command(rpc), flowTarget: binding()})).error, 'FLOW_TARGET_TAB_MISMATCH');
    assert.equal(h.calls.fetch.length + h.calls.captcha.length + h.calls.created.length, 0);
  });
}

for (const change of [projectUrl('/u/0'), projectUrl('/u/1', OTHER), 'https://example.test/', 'https://flow.google.com/u/1/']) {
  test(`bound tab navigation before dispatch STOP: ${change}`, async () => {
    const h = harness([tab(1, projectUrl('/u/0')), tab(2, change)], {connection: CONNECTION});
    assert.equal((await h.run({...command(), flowTarget: binding()})).error, 'FLOW_TARGET_TAB_MISMATCH');
    assert.equal(h.calls.fetch.length + h.calls.captcha.length, 0);
  });
}

for (const connection of [null, OTHER]) {
  test(`unknown/mismatched extension identity ${connection} STOP`, async () => {
    const h = harness([tab(2)], {connection});
    assert.equal((await h.run({...command(), flowTarget: binding()})).error, 'FLOW_TARGET_CONNECTION_MISMATCH');
    assert.equal(h.calls.fetch.length + h.calls.captcha.length, 0);
  });
}

test('binding project and generation payload must agree', async () => {
  const h = harness([tab(2)], {connection: CONNECTION});
  assert.equal((await h.run({...command('ogiZ0b', OTHER), flowTarget: binding()})).error, 'FLOW_TARGET_PROJECT_MISMATCH');
  assert.equal(h.calls.fetch.length + h.calls.captcha.length, 0);
});

for (const action of ['close', 'account', 'connection', 'pending-navigation']) {
  test(`bound tab changes during async preparation: ${action} STOP without submit`, async () => {
    const h = harness([tab(1, projectUrl('/u/0')), tab(2)], {connection: CONNECTION, afterCaptcha: (tabs, id) => {
      if (action === 'close') tabs.delete(id);
      if (action === 'account') tabs.get(id).url = projectUrl('/u/0');
      if (action === 'connection') h.connection(OTHER);
      if (action === 'pending-navigation') tabs.get(id).pendingUrl = projectUrl('/u/0');
    }});
    assert.match((await h.run({...command(), flowTarget: binding()})).error, /^FLOW_TARGET_/);
    assert.equal(h.calls.fetch.length, 0);
    assert.deepEqual(h.calls.captcha.map(call => call.id), [2]);
  });
}

for (const prefix of ['/u/0', '/u/1', '/u/12', '']) {
  test(`account prefix ${prefix || '(none)'} and source-path come from selected tab`, async () => {
    const h = harness([tab(7, projectUrl(prefix))]);
    const result = await h.run(command());
    assert.equal(result.status, 200);
    assert.equal(h.calls.fetch.length, 1);
    const { url, init, tabId } = h.calls.fetch[0];
    assert.equal(url.origin, 'https://flow.google.com');
    assert.equal(url.pathname, `${prefix}/_/AiSandboxAngularFrontend/data/batchexecute`);
    assert.equal(url.searchParams.get('source-path'), `${prefix}/project/${PROJECT}`);
    assert.equal(url.searchParams.get('rpcids'), 'maseQ');
    assert.equal(init.credentials, 'include');
    assert.deepEqual(Object.keys(init.headers).sort(), ['content-type', 'x-same-domain']);
    assert.equal(init.headers['x-same-domain'], '1');
    assert.equal(init.method, 'POST');
    assert.equal(init.body.get('at'), 'fixture-at-7');
    assert.equal(url.searchParams.get('f.sid'), 'fixture-sid-7');
    assert.ok(init.body.get('f.req').includes('fixture-captcha-7'));
    assert.equal(JSON.parse(JSON.parse(init.body.get('f.req'))[0][0][1])[0][5], PROJECT);
    assert.equal(tabId, h.calls.captcha[0].id);
    assert.equal(h.calls.captcha.length, 1);
    assert.equal(h.calls.created.length, 0);
    assert.equal(h.calls.scripts[0].world, 'MAIN');
  });
}

test('matching project tab wins over an unrelated active tab; captcha cannot pick the other tab', async () => {
  const h = harness([tab(1, projectUrl('/u/0', OTHER), { active: true }), tab(2)]);
  await h.run(command());
  assert.deepEqual(h.calls.captcha.map(x => x.id), [2]);
  assert.deepEqual(h.calls.fetch.map(x => x.tabId), [2]);
});

for (const candidate of [projectUrl('/u/1', OTHER), 'https://flow.google.com/u/1/', 'https://flow.google.com/']) {
  test(`project mismatch fails closed for ${candidate}`, async () => {
    const h = harness([tab(1, candidate)]);
    assert.equal((await h.run(command())).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
    assert.equal(h.calls.captcha.length, 0);
    assert.equal(h.calls.fetch.length, 0);
    assert.equal(h.calls.scripts.length, 0);
    assert.equal(h.calls.created.length, 0);
  });
}

test('missing project tab never opens a root tab for a project-scoped request', async () => {
  const h = harness([]);
  assert.equal((await h.run(command())).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
  assert.equal(h.calls.created.length + h.calls.captcha.length + h.calls.fetch.length, 0);
});

for (const rpc of ['ogiZ0b', 'eb1hJf', 'MZZa6b', 'YhhmEf', 'Zzl0ze']) {
  test(`${rpc} project slot is checked, not just reference upload`, async () => {
    const bad = harness([tab(2, projectUrl('/u/0', OTHER))]);
    assert.equal((await bad.run(command(rpc))).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
    assert.equal(bad.calls.captcha.length + bad.calls.fetch.length, 0);
    const good = harness([tab(2)]);
    assert.equal((await good.run(command(rpc))).status, 200);
    assert.equal(good.calls.fetch.length, 1);
  });
}

test('malformed scoped payload and conflicting image contexts fail before captcha/fetch', async () => {
  const bad = command(); bad.freq = 'not-json';
  const invalidId = command('maseQ', 'not-a-uuid');
  const multiple = command(); const multi = JSON.parse(multiple.freq); multi[0].push(multi[0][0]); multiple.freq = JSON.stringify(multi);
  const conflict = command('ogiZ0b'); const outer = JSON.parse(conflict.freq); const inner = JSON.parse(outer[0][0][1]);
  inner[1][0][7][5] = OTHER; outer[0][0][1] = JSON.stringify(inner); conflict.freq = JSON.stringify(outer);
  for (const cmd of [bad, invalidId, multiple, conflict]) {
    const h = harness([tab(2)]);
    assert.equal((await h.run(cmd)).error, 'INVALID_BATCH_PROJECT_CONTEXT');
    assert.equal(h.calls.captcha.length + h.calls.fetch.length, 0);
  }
});

test('navigation before captcha is detected', async () => {
  const h = harness([tab(2)], { getUrl: projectUrl('/u/1', OTHER) });
  assert.equal((await h.run(command())).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
  assert.equal(h.calls.captcha.length + h.calls.fetch.length, 0);
});

for (const changedUrl of [projectUrl('/u/1', OTHER), projectUrl('/u/0'), 'https://example.test/']) {
  test(`navigation during captcha is rejected before fetch: ${changedUrl}`, async () => {
    const h = harness([tab(2)], { afterCaptcha: (tabs, id) => { tabs.get(id).url = changedUrl; } });
    assert.equal((await h.run(command())).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
    assert.equal(h.calls.captcha.length, 1);
    assert.equal(h.calls.fetch.length, 0);
  });
}

test('captcha failure never switches to another tab or sends fetch', async () => {
  const h = harness([tab(2), tab(3)], { captchaError: true });
  assert.match((await h.run(command())).error, /^CAPTCHA_FAILED/);
  assert.deepEqual(h.calls.captcha.map(c => c.id), [2]);
  assert.equal(h.calls.fetch.length, 0);
});

test('discarded matching tab is revived without choosing unrelated healthy tab', async () => {
  const h = harness([tab(1, projectUrl('/u/0', OTHER)), tab(2, projectUrl(), { discarded: true })]);
  assert.equal((await h.run(command())).status, 200);
  assert.deepEqual(h.calls.reload, [2]);
  assert.deepEqual(h.calls.captcha.map(c => c.id), [2]);
});

for (const rpc of ['as29s', 'jwpduf']) {
  test(`${rpc} media/operation UUID is not mistaken for project UUID`, async () => {
    const h = harness([tab(7, projectUrl('/u/1', OTHER))]);
    assert.equal((await h.run(command(rpc))).status, 200);
    assert.equal(h.calls.captcha.length, 0);
    assert.equal(h.calls.fetch[0].url.pathname, '/u/1/_/AiSandboxAngularFrontend/data/batchexecute');
  });
}

test('unscoped root-tab recovery remains available without an account prefix', async () => {
  const h = harness([]);
  assert.equal((await h.run(command('as29s'))).status, 200);
  assert.deepEqual(h.calls.created, ['https://flow.google.com/']);
  assert.equal(h.calls.fetch[0].url.pathname, '/_/AiSandboxAngularFrontend/data/batchexecute');
});

test('legacy labs tab preserves its existing origin and root RPC path', async () => {
  const h = harness([tab(1, `https://labs.google/fx/tools/flow/project/${PROJECT}`)]);
  assert.equal((await h.run(command())).status, 200);
  assert.equal(h.calls.fetch[0].url.origin, 'https://labs.google');
  assert.equal(h.calls.fetch[0].url.pathname, '/_/AiSandboxAngularFrontend/data/batchexecute');
  assert.deepEqual(h.calls.captcha.map(c => c.id), [1]);
});

test('missing page token still fails locally without a fetch', async () => {
  const h = harness([tab(2)], { noAt: true });
  assert.equal((await h.run(command())).error, 'NO_AT_TOKEN');
  assert.equal(h.calls.fetch.length, 0);
});

test('HTTP failure is returned without a retry or fallback account', async () => {
  const h = harness([tab(2)], { status: 401 });
  assert.equal((await h.run(command())).status, 401);
  assert.equal(h.calls.fetch.length, 1);
  assert.equal(h.calls.captcha.length, 1);
});

test('minted tokens/session values stay out of logs, popup messages and storage', async () => {
  const h = harness([tab(2, projectUrl() + '?ignored=fixture-url-secret#fixture-fragment')]);
  await h.handle(command());
  const visible = JSON.stringify([h.calls.logs, h.calls.messages, h.calls.writes]);
  for (const secret of ['fixture-at-2', 'fixture-sid-2', 'fixture-captcha-2', 'fixture-url-secret', 'fixture-fragment']) {
    assert.equal(visible.includes(secret), false);
  }
  assert.equal(h.calls.fetch[0].url.search.includes('fixture-url-secret'), false);
  assert.equal(Object.keys(h.calls.fetch[0].init.headers).some(k => /cookie|authorization|sapisid/i.test(k)), false);
});

// Run the new real mint/bridge together with the unchanged background routing.
for (const captchaMode of ['captured', 'wrapped', 'legacy']) {
  test(`ogiZ0b with ${captchaMode} captcha stays on the matching /u/1/ project tab`, async () => {
    const h = harness([tab(1, projectUrl('/u/0', OTHER), { active: true }), tab(2)],
      { realCaptcha: true, captchaMode });
    assert.equal((await h.run(command('ogiZ0b'))).status, 200);
    assert.deepEqual([...h.captchaPages.keys()], [2]);
    assert.deepEqual(h.calls.captcha.map(c => c.id), [2]);
    assert.deepEqual(h.calls.fetch.map(c => c.tabId), [2]);
    const { url, init } = h.calls.fetch[0];
    assert.equal(url.pathname, '/u/1/_/AiSandboxAngularFrontend/data/batchexecute');
    assert.equal(url.searchParams.get('source-path'), `/u/1/project/${PROJECT}`);
    assert.equal(url.searchParams.get('hl'), 'en-AU');
    const inner = JSON.parse(JSON.parse(init.body.get('f.req'))[0][0][1]);
    assert.equal(inner[3][5], PROJECT);
    assert.equal(inner[1][0][7][5], PROJECT);
    assert.equal(inner[3][10][0], 'fixture-2-IMAGE_GENERATION');
    assert.equal(inner[1][0][7][10][0], 'fixture-2-IMAGE_GENERATION');
    assert.equal(h.captchaPages.get(2).calls.execute[0].action, 'IMAGE_GENERATION');
    assert.equal(h.calls.created.length, 0);
  });
}

test('new captcha bootstrap cannot bypass project mismatch or mint on another account', async () => {
  const h = harness([tab(1, projectUrl('/u/0', OTHER))], { realCaptcha: true });
  assert.equal((await h.run(command('ogiZ0b'))).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
  assert.equal(h.captchaPages.size, 0);
  assert.equal(h.calls.captcha.length + h.calls.fetch.length + h.calls.created.length, 0);
});

test('navigation after the real wrapper-safe mint still blocks ogiZ0b network submission', async () => {
  const h = harness([tab(2)], { realCaptcha: true, captchaMode: 'wrapped',
    afterCaptcha: (tabs, id) => { tabs.get(id).url = projectUrl('/u/0'); } });
  assert.equal((await h.run(command('ogiZ0b'))).error, 'FLOW_PROJECT_CONTEXT_MISMATCH');
  assert.equal(h.captchaPages.get(2).calls.execute[0].action, 'IMAGE_GENERATION');
  assert.equal(h.calls.fetch.length, 0);
  assert.equal(h.calls.created.length, 0);
});

function rpcResponse(entries) {
  const chunk = JSON.stringify(entries);
  return `)]}'\n${chunk.length}\n${chunk}\n`;
}
const rpcEntry = (payload = [[]], rpc = 'Zzl0ze') => ['wrb.fr', rpc, JSON.stringify(payload), null, null, null];
const validationFixtures = [
  ['success beyond 800 code units', rpcResponse([rpcEntry([['synthetic-private-media'.repeat(80)]])]), 'success', 'validated'],
  ['empty listing', rpcResponse([rpcEntry([])]), 'success', 'validated'],
  ['HTTP 200 RPC error', rpcResponse([['wrb.fr', 'Zzl0ze', null, null, null, [16, 'synthetic-private-error']]]), 'error', 'rpc_error'],
  ['error slot with payload', rpcResponse([[...rpcEntry(), 'ignored'].map((v, i) => i === 5 ? [7] : v)]), 'error', 'rpc_error'],
  ['payload error', rpcResponse([rpcEntry({error: 'synthetic-private-error'})]), 'error', 'rpc_payload_error'],
  ['malformed', 'synthetic-private-invalid', 'unknown', 'invalid_response'],
  ['truncated', rpcResponse([rpcEntry()]).slice(0, -4), 'unknown', 'invalid_response'],
  ['truncated after valid chunk', rpcResponse([rpcEntry()]) + '9\n[[', 'unknown', 'invalid_response'],
  ['wrong RPC ID', rpcResponse([rpcEntry([], 'as29s')]), 'unknown', 'rpc_not_found'],
  ['wrong envelope tag', rpcResponse([['not-wrb.fr', 'Zzl0ze', '[]']]), 'unknown', 'rpc_not_found'],
  ['malformed inner JSON', rpcResponse([['wrb.fr', 'Zzl0ze', '[synthetic-private-invalid']]), 'unknown', 'invalid_response'],
  ['null inner JSON', rpcResponse([['wrb.fr', 'Zzl0ze', 'null']]), 'unknown', 'invalid_payload'],
  ['duplicate matching entries', rpcResponse([rpcEntry(), rpcEntry()]), 'unknown', 'ambiguous_rpc'],
  ['separate complete chunks', rpcResponse([rpcEntry([], 'as29s')]) + rpcResponse([rpcEntry()]).split('\n').slice(1).join('\n'), 'success', 'validated'],
  ['nested fake envelope', rpcResponse([['not-wrb.fr', [rpcEntry()]]]), 'unknown', 'rpc_not_found'],
  ['sensitive escaped content', rpcResponse([rpcEntry([['synthetic-private-cookie', 'synthetic-private-at',
    'Bearer synthetic-private-token', 'https://private.invalid/media?secret=synthetic-private-url', '\"}][\\\n😀']])]), 'success', 'validated'],
];
for (const [name, response, outcome, reason] of validationFixtures) {
  test(`validation only: ${name}`, async () => {
    const h = harness([tab(2)], {response, connection: CONNECTION});
    await h.handle({...command('Zzl0ze'), match: 'Zzl0ze', flowTarget: binding(), validationOnly: true});
    assert.equal(h.calls.fetch.length, 1);
    assert.equal(h.calls.captcha.length + h.calls.created.length + h.calls.reload.length, 0);
    assert.deepEqual(h.calls.bridge, [{id: 'test-command', validation: {
      google_http_status: 200, rpc_id: 'Zzl0ze', outcome, reason,
    }}]);
    assert.equal(JSON.stringify([h.calls.bridge, h.calls.logs, h.calls.writes, h.calls.messages]).includes('synthetic-private'), false);
    for (const secret of ['fixture-at-2', 'fixture-sid-2', 'fixture-captcha-2']) {
      assert.equal(JSON.stringify([h.calls.bridge, h.calls.logs, h.calls.writes, h.calls.messages]).includes(secret), false);
    }
  });
}
test('validation only sanitizes HTTP and transport failures without retry', async () => {
  for (const options of [{status: 403}, {fetchError: true}, {noAt: true}]) {
    const h = harness([tab(2)], {...options, response: 'synthetic-private-body', connection: CONNECTION});
    await h.handle({...command('Zzl0ze'), flowTarget: binding(), validationOnly: true});
    const summary = h.calls.bridge[0].validation;
    assert.equal(summary.outcome, options.status ? 'error' : 'unknown');
    assert.equal(summary.reason, options.status ? 'http_error' : 'transport_error');
    assert.ok(h.calls.fetch.length <= 1);
    assert.equal(JSON.stringify([h.calls.bridge, h.calls.logs, h.calls.messages, h.calls.writes]).includes('synthetic-private'), false);
  }
});
test('validation only rejects other RPCs and captcha before any work', async () => {
  for (const cmd of [command('ogiZ0b'), {...command('Zzl0ze'), captchaAction: 'IMAGE_GENERATION'},
    {...command('Zzl0ze'), validationOnly: 'true'}]) {
    const h = harness([tab(2)]);
    await h.handle({validationOnly: true, ...cmd});
    assert.equal(h.calls.bridge[0].validation.reason, 'invalid_request');
    assert.equal(h.calls.fetch.length + h.calls.captcha.length, 0);
  }
});
test('default and explicit OFF preserve match slicing in UTF-16 code units', async () => {
  const response = 'prefix:Zzl0ze' + '😀'.repeat(500);
  for (const opt of [{}, {validationOnly: false}]) {
    const h = harness([tab(2)], {response});
    const result = await h.run({...command('Zzl0ze'), match: 'Zzl0ze', ...opt});
    assert.equal(result.text, response.slice(response.indexOf('Zzl0ze'), response.indexOf('Zzl0ze') + 800));
    assert.equal(result.text.length, 800);
    assert.equal(result.validation, undefined);
  }
});
