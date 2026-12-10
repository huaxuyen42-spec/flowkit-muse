const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { captchaPage, source, extension } = require('./helpers/extension_captcha.cjs');

test('manifest bootstraps capture before SDK and mint in MAIN world at document_start', () => {
  const manifest = JSON.parse(source('manifest.json'));
  const main = manifest.content_scripts.find(s => s.world === 'MAIN');
  assert.equal(main.run_at, 'document_start');
  assert.deepEqual(main.js, ['hijack_bypass.js', 'recaptcha_enterprise.js', 'recaptcha__en.js', 'injected.js']);
  assert.ok(main.matches.includes('https://flow.google.com/*'));
  for (const file of main.js) assert.ok(fs.statSync(path.join(extension, file)).isFile());
  const bridge = manifest.content_scripts.find(s => s.js.includes('content.js'));
  assert.notEqual(bridge.world, 'MAIN');
  assert.equal(bridge.run_at, 'document_start');
  assert.deepEqual(bridge.matches, main.matches);
});

for (const captureLevel of [1, 2, 3]) {
  test(`early capture L${captureLevel} keeps original execute after Flow installs its wrapper`, async () => {
    const h = captchaPage({ captureLevel });
    assert.equal(h.evaluate('grecaptcha.enterprise.execute.toString().includes("extension_hijack_detected")'), true);
    assert.equal(typeof h.page.__fk_hijack.pristine, 'function');
    const result = await h.request();
    assert.equal(result.token, 'fixture-page-IMAGE_GENERATION');
    assert.equal(h.calls.execute.length, 1);
    assert.equal(h.calls.execute[0].action, 'IMAGE_GENERATION');
    assert.equal(h.calls.execute[0].bound, true);
    assert.equal(h.calls.execute[0].input, 'fixture-site-key');
    assert.equal(h.calls.render.length, 0);
    assert.equal(h.calls.network.length, 0);
    assert.equal(h.evaluate('Object.assign === originalAssign'), true);
    assert.equal(h.evaluate('Object.getOwnPropertyDescriptor(grecaptcha.enterprise, "execute").get'), undefined);
  });
}

test('late wrapper is detected; forced action is corrected and Object.assign restored', async () => {
  const h = captchaPage({ mode: 'wrapped' });
  assert.equal(h.page.__fk_hijack.pristine, null);
  assert.equal(h.page.__fk_hijack.trapped, true);
  assert.equal((await h.request()).token, 'fixture-page-IMAGE_GENERATION');
  assert.equal(h.calls.execute.length, 1);
  assert.equal(h.calls.execute[0].action, 'IMAGE_GENERATION');
  assert.equal(h.evaluate('Object.assign === originalAssign'), true);
  assert.equal(h.calls.network.length, 0);
});

test('legacy/no-helper path renders once and executes widget id, never the site key', async () => {
  const h = captchaPage({ mode: 'legacy' });
  assert.equal((await h.request('one')).token, 'fixture-page-IMAGE_GENERATION');
  assert.equal((await h.request('two', 'VIDEO_GENERATION')).token, 'fixture-page-VIDEO_GENERATION');
  assert.deepEqual(h.calls.created, ['div']);
  assert.equal(h.calls.render.length, 1);
  assert.equal(h.calls.render[0].sitekey, 'fixture-site-key');
  assert.equal(h.calls.render[0].size, 'invisible');
  assert.deepEqual(h.calls.execute.map(c => c.input), [0, 0]);
  assert.deepEqual(h.calls.execute.map(c => c.action), ['IMAGE_GENERATION', 'VIDEO_GENERATION']);
});

test('concurrent bridge requests serialize and keep their own action/request id', async () => {
  const h = captchaPage({ mode: 'wrapped', pending: true });
  const first = h.request('one', 'IMAGE_GENERATION');
  const second = h.request('two', 'VIDEO_GENERATION');
  await h.flush();
  assert.deepEqual(h.calls.execute.map(c => c.action), ['IMAGE_GENERATION']);
  h.calls.pending[0].resolve('token-one');
  assert.equal((await first).token, 'token-one');
  await h.flush();
  assert.deepEqual(h.calls.execute.map(c => c.action), ['IMAGE_GENERATION', 'VIDEO_GENERATION']);
  h.calls.pending[1].resolve('token-two');
  assert.equal((await second).token, 'token-two');
  assert.equal(h.evaluate('Object.assign === originalAssign'), true);
  assert.equal(h.listeners.get('CAPTCHA_RESULT').size, 0);
});

test('wrapper failure is bounded, restores Object.assign and releases next mint', async () => {
  const options = { mode: 'wrapped', executeFailure: true };
  const h = captchaPage(options);
  const failed = h.request('failure');
  await h.flush();
  await h.advance(1200);
  assert.match((await failed).error, /fixture execute failed/);
  assert.equal(h.calls.execute.length, 2);
  assert.equal(h.evaluate('Object.assign === originalAssign'), true);
  options.executeFailure = false;
  assert.equal((await h.request('recovered')).token, 'fixture-page-IMAGE_GENERATION');
  assert.equal(h.calls.network.length, 0);
});

test('render failure returns error without falling back to direct site-key execute', async () => {
  const h = captchaPage({ mode: 'legacy', renderFailure: true });
  const result = h.request();
  await h.flush();
  await h.advance(1200);
  assert.match((await result).error, /render_threw/);
  assert.equal(h.calls.execute.length, 0);
  assert.equal(h.calls.network.length, 0);
});

test('installed capture helper also supports an SDK with no Flow wrapper', async () => {
  const h = captchaPage({ wrap: false });
  assert.equal(h.page.__fk_hijack.trapped, false);
  assert.equal((await h.request()).token, 'fixture-page-IMAGE_GENERATION');
  assert.equal(h.calls.execute.length, 1);
  assert.equal(h.calls.execute[0].bound, true);
});

test('hung wrapper mint times out with no token and restores Object.assign', async () => {
  const h = captchaPage({ mode: 'wrapped', pending: true });
  const result = h.request();
  await h.flush();
  await h.advance(17200); // Two upstream 8s mint deadlines plus bounded retry delays.
  assert.equal((await result).error, 'execute_hang');
  assert.equal(h.calls.execute.length, 2);
  assert.equal(h.evaluate('Object.assign === originalAssign'), true);
  assert.equal(h.calls.network.length, 0);
});
