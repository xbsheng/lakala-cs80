import assert from 'node:assert/strict';
import { test } from 'node:test';

test('editing, user pause and screensaver never override Host ownership', async (t) => {
  globalThis.Image = class Image {};
  t.after(() => { delete globalThis.Image; });
  const { state, W, H } = await import('./web/core.js');
  const { Pusher } = await import('./web/pusher.js');
  const pixels = new Uint8ClampedArray(W * H * 4);
  const frames = [];
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    requests.push(path);
    if (path === '/api/push/claim') {
      assert.equal(options.headers['X-CS80-Source'], 'browser');
      return Response.json(status);
    }
    assert.equal(options.headers['X-CS80-Lease'], status.lease);
    assert.equal(options.headers['X-CS80-Session'], status.session);
    frames.push({ path, headers: options.headers, body: options.body });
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

  Object.assign(status, { completed: 2, need_full: false });
  pixels[0] = 255;
  await browser.tick(new Map());
  assert.equal(frames.at(-1).path, '/api/patch');
  assert.equal(frames.at(-1).headers['X-CS80-Base'], '2');

  // A patch accepted by Host can still fail on the device. Recovery must
  // submit the latest canvas, including edits made after the failed patch.
  Object.assign(status, { pending: 3 });
  pixels[5] = 255;
  await browser.tick(new Map());
  assert.equal(seq, 3);
  Object.assign(status, { pending: null, failed: 3, need_full: true });
  await browser.tick(new Map());
  assert.equal(seq, 4);
  assert.equal(frames.at(-1).path, '/api/frame');
  assert.deepEqual(Array.from(frames.at(-1).body.slice(0, 6)), [255, 0, 0, 0, 255, 0]);

  Object.assign(status, { completed: 4, need_full: false });
  await browser.tick(new Map());
  assert.equal(seq, 4);
  Object.assign(status, { session: 'reconnected', completed: null, need_full: true });
  await browser.tick(new Map());
  assert.equal(seq, 5);
  assert.equal(frames.at(-1).path, '/api/frame');
  assert.deepEqual(frames.at(-1).body, frames.at(-2).body);
});
