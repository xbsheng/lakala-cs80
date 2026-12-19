// 无设备编辑器回归：node --test panel/test_editor.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';

test('mixed layout edits, reloads and renews module previews', async (t) => {
  const ctx = {
    fillRect() {},
    fillText() {},
    drawImage() {},
  };
  const nodes = new Map();
  for (const id of ['board', 'grid', 'custom-holder', 'custom-canvas', 'zoom-val',
    'palette', 'page-tabs', 'inspector-body']) {
    nodes.set('#' + id, {
      innerHTML: '',
      style: { setProperty() {} },
      getContext: () => ctx,
      addEventListener() {},
      querySelector: () => null,
      querySelectorAll: () => [],
    });
  }
  const tabs = ['main', 'legacy', 'stockpage', 'future'].map((id) => ({ dataset: { id } }));
  nodes.get('#page-tabs').querySelectorAll = () => tabs;
  const controls = new Map();
  nodes.get('#inspector-body').querySelectorAll = (selector) => {
    assert.equal(selector, '[data-page]');
    return [...nodes.get('#inspector-body').innerHTML.matchAll(/data-page="([^"]+)"/g)]
      .map(([, field]) => {
        const input = {
          dataset: { page: field },
          addEventListener(event, handler) {
            assert.equal(event, 'change');
            this.change = handler;
          },
        };
        controls.set(field, input);
        return input;
      });
  };
  globalThis.window = {
    GridStack: {
      init: () => ({ cellHeight() {}, on() {}, destroy() {} }),
    },
  };
  globalThis.document = {
    createElement: () => ({ getContext: () => ctx }),
    querySelector: (selector) => nodes.get(selector),
    querySelectorAll: () => [],
    addEventListener() {},
  };
  globalThis.Image = class {};
  globalThis.location = { protocol: 'http:', hostname: 'localhost' };
  Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => null } });
  globalThis.createImageBitmap = async () => ({ close() {} });
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const drawn = t.mock.method(ctx, 'drawImage');
  const hints = t.mock.method(ctx, 'fillText');
  let disk = {
    version: 2,
    activePage: 'stockpage',
    theme: { bg: '#113355' },
    pages: [
      { id: 'main', type: 'grid', name: '主页', widgets: [] },
      { id: 'legacy', type: 'custom', name: '旧版', module: 'pages/stock.js', config: { title: '旧' } },
      { id: 'stockpage', type: 'rust', name: '新版', page: 'stock', config: { title: '新' } },
      { id: 'future', type: 'rust', name: '未知', page: 'future-module', config: { keep: true } },
    ],
  };
  const leases = [];
  let failLease = false;
  t.mock.method(globalThis, 'fetch', async (url, opts) => {
    if (url === '/api/layout') {
      if (opts?.method === 'PUT') {
        disk = JSON.parse(opts.body);
        return Response.json({ ok: true });
      }
      return Response.json(disk);
    }
    if (url === '/api/pages/active') {
      disk.activePage = JSON.parse(opts.body).id;
      return Response.json({ ok: true });
    }
    const parsed = new URL(url);
    if (parsed.pathname === '/preview/page') {
      assert.equal(opts.method, 'POST');
      leases.push(parsed.searchParams.get('page'));
      return new Response(null, { status: failLease ? 503 : 200 });
    }
    assert.equal(parsed.pathname, '/preview.png');
    return new Response('test preview');
  });

  const { state } = await import('./web/core.js');
  const { initEditor, reloadLayout } = await import('./web/editor.js');
  const { Pusher } = await import('./web/pusher.js');
  await initEditor();
  assert.match(nodes.get('#page-tabs').innerHTML, />Rust</);
  assert.match(nodes.get('#page-tabs').innerHTML, />自定义</);
  assert.match(nodes.get('#page-tabs').innerHTML, />0 组件</);
  assert.match(nodes.get('#inspector-body').innerHTML, /data-page="page" value="stock"/);
  assert.deepEqual(leases, ['stockpage']);
  await new Pusher().compose(new Map());
  assert.ok(hints.mock.calls.some(({ arguments: [message] }) => message.includes('需要 Rust renderer')));
  t.mock.timers.tick(1100);
  await setImmediate();
  assert.equal(drawn.mock.callCount(), 1);
  t.mock.timers.tick(1400);
  await setImmediate();
  assert.deepEqual(leases, ['stockpage', 'stockpage']);

  controls.get('page').value = 'different-page';
  controls.get('page').change();
  controls.get('config').value = '{"title":"已编辑","symbols":"sh600519"}';
  controls.get('config').change();
  t.mock.timers.tick(250);
  assert.deepEqual(disk.theme, { bg: '#113355' });
  assert.equal(disk.pages[2].page, 'different-page');
  assert.deepEqual(disk.pages[2].config, { title: '已编辑', symbols: 'sh600519' });
  await reloadLayout();
  assert.deepEqual(state.layout.pages[2], disk.pages[2]);

  await tabs[1].onclick();
  assert.match(nodes.get('#inspector-body').innerHTML, /data-page="module" value="pages\/stock\.js"/);
  controls.get('config').value = '{"title":"旧版已编辑"}';
  controls.get('config').change();
  t.mock.timers.tick(250);
  assert.deepEqual(disk.pages[1].config, { title: '旧版已编辑' });

  failLease = true;
  await tabs[3].onclick();
  assert.equal(leases.at(-1), 'future');
  assert.match(nodes.get('#inspector-body').innerHTML, /future-module/);
  assert.ok(hints.mock.calls.some(({ arguments: [message] }) => message.includes('预览不可用')));
  failLease = false;
  t.mock.timers.tick(2500);
  await setImmediate();
  assert.deepEqual(leases.slice(-2), ['future', 'future']);

  await tabs[0].onclick();
  const leaseCount = leases.length;
  const drawCount = drawn.mock.callCount();
  t.mock.timers.tick(10000);
  await setImmediate();
  assert.equal(leases.length, leaseCount);
  assert.equal(drawn.mock.callCount(), drawCount);
  assert.equal(nodes.get('#board').hidden, false);
  assert.deepEqual(disk.pages[3].config, { keep: true });
});
