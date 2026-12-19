import assert from 'node:assert/strict';
import { test } from 'node:test';

test('editing, user pause and screensaver never override Host ownership', async (t) => {
  globalThis.Image = class Image {};
  t.after(() => { delete globalThis.Image; });
  const { state, W, H } = await import('./web/core.js');
  const { Pusher } = await import('./web/pusher.js');
  const pixels = new Uint8ClampedArray(W * H * 4);
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    requests.push(path);
    if (path === '/api/push/claim') {
      assert.equal(options.headers['X-CS80-Source'], 'browser');
      return Response.json(status);
    }
    assert.equal(path, '/api/frame');
    assert.equal(options.headers['X-CS80-Lease'], status.lease);
    return Response.json({ queued: true, accepted: ++seq });
  });
  const document = { createElement: () => ({ getContext: () => ({
    fillRect() {},
    getImageData: () => ({ data: pixels }),
  }) }) };
  const previousDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  Object.defineProperty(globalThis, 'document', { value: document, configurable: true });
  t.after(() => {
    if (previousDocument) Object.defineProperty(globalThis, 'document', previousDocument);
    else delete globalThis.document;
    state.layout = null;
  });
  state.layout = { pages: [] };
  const requests = [];
  let seq = 0;
  const status = {
    source: 'saver', lease: null, session: 'session', pending: null,
    completed: null, need_full: true, ready: true,
  };

  const editor = new Pusher({ editOnly: true });
  await editor.tick(new Map());
  assert.deepEqual(requests, []);

  const browser = new Pusher();
  browser.userPaused = true;
  browser.saverActive = true;
  await browser.tick(new Map());
  browser.saverActive = false;
  Object.assign(status, { source: 'browser', lease: 'owner-a' });
  await browser.tick(new Map());
  assert.equal(requests.includes('/api/frame'), false);

  browser.userPaused = false;
  Object.assign(status, { source: 'rust', lease: null });
  await browser.tick(new Map());
  assert.equal(requests.includes('/api/frame'), false);

  Object.assign(status, { source: 'browser', lease: 'owner-b' });
  await browser.tick(new Map());
  assert.equal(seq, 1);
  Object.assign(status, { pending: 1 });
  await browser.tick(new Map());
  assert.equal(seq, 1);
  Object.assign(status, { pending: null, completed: 1, need_full: false });
  await browser.tick(new Map());
  assert.equal(seq, 1);

  // Saver can enter and leave between polls. Even identical pixels need a full
  // frame after the Host reissues the browser lease.
  Object.assign(status, { lease: 'owner-c', need_full: true });
  await browser.tick(new Map());
  assert.equal(seq, 2);
});
