const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const extension = path.join(__dirname, '..', '..', 'extension');
const source = name => fs.readFileSync(path.join(extension, name), 'utf8');

// Actual capture/mint/bridge code; only Chrome, the DOM and Google SDK are
// fixtures. No browser or Google code runs, and network access always fails.
function captchaPage(options = {}) {
  const listeners = new Map(), timers = new Map(), elements = new Map();
  const calls = { execute: [], render: [], created: [], network: [], pending: [], messages: [] };
  let now = 0, timerId = 0, receiver;
  const timer = (fn, delay, interval = false) => {
    const id = ++timerId;
    timers.set(id, { fn, at: now + delay, delay, interval });
    return id;
  };
  const page = vm.createContext({
    calls, options,
    Date: class extends Date { static now() { return now; } },
    setTimeout: (fn, delay) => timer(fn, delay),
    clearTimeout: id => timers.delete(id),
    setInterval: (fn, delay) => timer(fn, delay, true),
    clearInterval: id => timers.delete(id),
    fetch: async (...args) => { calls.network.push(args); throw new Error('Network forbidden'); },
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init.detail; } },
    addEventListener(type, listener) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(listener);
    },
    removeEventListener(type, listener) { listeners.get(type)?.delete(listener); },
    dispatchEvent(event) {
      for (const listener of [...(listeners.get(event.type) || [])]) listener(event);
    },
    document: {
      getElementById: id => elements.get(id),
      createElement(tag) {
        calls.created.push(tag);
        if (tag === 'script') throw new Error('DOM script injection is forbidden');
        return { style: {} };
      },
      documentElement: { appendChild(element) { elements.set(element.id, element); } },
    },
    chrome: { runtime: {
      onMessage: { addListener(fn) { receiver = fn; } },
      sendMessage: async msg => calls.messages.push(msg),
    } },
  });
  page.window = page;
  const evaluate = text => vm.runInContext(text, page);
  const load = name => vm.runInContext(source(name), page, { filename: name });
  const mode = options.mode || 'captured';
  if (options.captureLevel >= 2) evaluate('window.grecaptcha = {}');
  if (options.captureLevel >= 3) evaluate('window.grecaptcha.enterprise = {}');
  if (mode === 'captured') load('hijack_bypass.js');
  evaluate(`
    window.___grecaptcha_cfg = { clients: { 0: { sitekey: 'fixture-site-key' } } };
    const sdk = {
      ready(callback) { callback(); },
      render(host, config) {
        calls.render.push({ host: host.id, sitekey: config.sitekey, size: config.size });
        if (options.renderFailure) throw new Error('fixture render failed');
        return 0; // Zero is a valid widget id.
      },
      execute(input, config) {
        calls.execute.push({ input, action: config.action, bound: this === window.grecaptcha.enterprise });
        if (options.executeFailure) throw new Error('fixture execute failed');
        if (options.pending) return new Promise((resolve, reject) => calls.pending.push({ resolve, reject }));
        return Promise.resolve('fixture-' + (options.label || 'page') + '-' + config.action);
      },
    };
    if (options.captureLevel >= 3) Object.assign(window.grecaptcha.enterprise, sdk);
    else if (options.captureLevel >= 2) window.grecaptcha.enterprise = sdk;
    else window.grecaptcha = { enterprise: sdk };
    const originalExecute = window.grecaptcha.enterprise.execute;
    const originalAssign = Object.assign;
    if (options.mode !== 'legacy' && options.wrap !== false) {
      window.grecaptcha.enterprise.execute = function(input, config) {
        return originalExecute.call(this, input, Object.assign({}, config, { action: 'extension_hijack_detected' }));
      };
    }
  `);
  if (mode === 'wrapped') load('hijack_bypass.js');
  load('injected.js');
  load('content.js');
  const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
  const advance = async ms => {
    const end = now + ms;
    while (true) {
      const next = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) break;
      const [id, t] = next;
      now = t.at;
      if (t.interval) t.at += t.delay;
      else timers.delete(id);
      t.fn();
      await flush();
    }
    now = end;
    await flush();
  };
  const request = (requestId = 'test-captcha', pageAction = 'IMAGE_GENERATION') => new Promise(resolve => {
    receiver({ type: 'GET_CAPTCHA', requestId, pageAction }, {}, resolve);
  });
  return { page, calls, evaluate, flush, advance, request, listeners };
}

module.exports = { captchaPage, source, extension };
