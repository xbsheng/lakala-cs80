// 无设备编辑器回归：node --test panel/test_editor.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';

test('module previews wait for matching revisions and ignore late bitmaps after a page switch', async (t) => {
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
  let holdBitmap;
  globalThis.createImageBitmap = async (blob) => {
    const label = await blob.text();
    if (label === 'delayed') await new Promise((resolve) => { holdBitmap = resolve; });
    return { label, close() {} };
  };
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const drawn = t.mock.method(ctx, 'drawImage');
  const hints = t.mock.method(ctx, 'fillText');
  let disk = {
    version: 2,
    activePage: 'stockpage',
    theme: { bg: '#113355' },
    pages: [
      { id: 'main', type: 'grid', name: '主页', widgets: [] },
      { id: 'other-grid', type: 'grid', name: '配置', widgets: [
        { id: 'news', type: 'news', config: { rotate: '12' }, cell: [0, 0, 1, 1] },
      ] },
      { id: 'legacy', type: 'custom', name: '旧版', module: 'pages/stock.js', config: { title: '旧' } },
      { id: 'stockpage', type: 'rust', name: '新版', page: 'stock', config: { title: '新' } },
      { id: 'future', type: 'rust', name: '未知', page: 'future-module', config: { keep: true } },
    ],
  };
  const previews = [];
  let revision = 'r1';
  let responseStatus = 202;
  let wrongMetadata = false;
  let bitmapLabel;
  t.mock.method(globalThis, 'fetch', async (url, opts) => {
    if (url === '/api/layout') {
      if (opts?.method === 'PUT') {
        disk = JSON.parse(opts.body);
        revision += '-next';
        return Response.json({ ok: true, layoutRevision: revision });
      }
      return Response.json({ ...disk, layoutRevision: revision });
    }
    if (url === '/api/pages/active') {
      disk.activePage = JSON.parse(opts.body).id;
      return Response.json({ ok: true });
    }
    const parsed = new URL(url);
    assert.equal(parsed.pathname, '/preview.png');
    const page = parsed.searchParams.get('page');
    assert.equal(parsed.searchParams.get('revision'), revision);
    previews.push({ page, revision, signal: opts.signal });
    return new Response(bitmapLabel ?? page, { status: responseStatus, headers: {
      'X-CS80-Preview-Page': encodeURIComponent(wrongMetadata ? 'another-page' : page),
      'X-CS80-Layout-Revision': revision,
    } });
  });

  const { state } = await import('./web/core.js');
  const { initEditor, reloadLayout } = await import('./web/editor.js');
  const { Pusher } = await import('./web/pusher.js');
  await initEditor();
  assert.match(nodes.get('#page-tabs').innerHTML, />Rust</);
  assert.match(nodes.get('#page-tabs').innerHTML, />自定义</);
  assert.match(nodes.get('#page-tabs').innerHTML, />0 组件</);
  assert.match(nodes.get('#inspector-body').innerHTML, /data-page="page" value="stock"/);
  assert.deepEqual(previews.map(({ page }) => page), ['stockpage']);
  await setImmediate();
  assert.equal(drawn.mock.callCount(), 0);
  assert.ok(hints.mock.calls.some(({ arguments: [message] }) => message.includes('等待 Rust renderer')));
  await new Pusher().compose(new Map());
  assert.ok(hints.mock.calls.some(({ arguments: [message] }) => message.includes('需要 Rust renderer')));
  responseStatus = 200;
  t.mock.timers.tick(2500);
  await setImmediate();
  assert.equal(drawn.mock.callCount(), 1);
  assert.deepEqual(previews.map(({ page }) => page), ['stockpage', 'stockpage']);

  controls.get('page').value = 'different-page';
  controls.get('page').change();
  controls.get('config').value = '{"title":"已编辑","symbols":"sh600519"}';
  controls.get('config').change();
  t.mock.timers.tick(250);
  await setImmediate();
  assert.deepEqual(disk.theme, { bg: '#113355' });
  assert.equal(disk.pages[1].widgets[0].config.rotate, 12);
  assert.equal(disk.pages[3].page, 'different-page');
  assert.deepEqual(disk.pages[3].config, { title: '已编辑', symbols: 'sh600519' });
  assert.equal(previews.at(-1).revision, 'r1-next');
  await reloadLayout();
  assert.deepEqual(state.layout.pages[3], disk.pages[3]);

  await tabs[1].onclick();
  assert.match(nodes.get('#inspector-body').innerHTML, /data-page="module" value="pages\/stock\.js"/);
  controls.get('config').value = '{"title":"旧版已编辑"}';
  controls.get('config').change();
  t.mock.timers.tick(250);
  await setImmediate();
  assert.deepEqual(disk.pages[2].config, { title: '旧版已编辑' });

  wrongMetadata = true;
  await tabs[3].onclick();
  assert.equal(previews.at(-1).page, 'future');
  assert.match(nodes.get('#inspector-body').innerHTML, /future-module/);
  await setImmediate();
  assert.ok(hints.mock.calls.some(({ arguments: [message] }) => message.includes('页面或版本不匹配')));
  wrongMetadata = false;
  bitmapLabel = 'delayed';
  t.mock.timers.tick(2500);
  await setImmediate();
  const late = previews.at(-1);
  assert.equal(late.page, 'future');
  assert.ok(holdBitmap);

  bitmapLabel = undefined;
  const toStock = tabs[2].onclick();
  const toLegacy = tabs[1].onclick();
  await Promise.all([toStock, toLegacy]);
  await setImmediate();
  assert.equal(late.signal.aborted, true);
  assert.equal(drawn.mock.calls.at(-1).arguments[0].label, 'legacy');
  const beforeLateBitmap = drawn.mock.callCount();
  holdBitmap();
  await setImmediate();
  assert.equal(drawn.mock.callCount(), beforeLateBitmap);

  await tabs[0].onclick();
  const previewCount = previews.length;
  const drawCount = drawn.mock.callCount();
  t.mock.timers.tick(10000);
  await setImmediate();
  assert.equal(previews.length, previewCount);
  assert.equal(drawn.mock.callCount(), drawCount);
  assert.equal(nodes.get('#board').hidden, false);
  assert.deepEqual(disk.pages[4].config, { keep: true });
});

test('Canvas isolates narrow news tiles and fits Chinese text around the status', async (t) => {
  const { state } = await import('./web/core.js');
  const { renderTile, tiles } = await import('./web/editor.js');
  const { card, THEME } = await import('./web/widgets.js');
  const calls = [];
  const text = [];
  const ctx = {
    textAlign: 'left',
    measureText(value) { return { width: [...String(value)].length * 10 }; },
    setTransform() {},
    clearRect() {},
    beginPath() {},
    roundRect() {},
    fill() {},
    stroke() {},
    rect(...rect) { calls.push(rect); },
    save() { calls.push('save'); },
    clip() { calls.push('clip'); },
    restore() { calls.push('restore'); },
    fillText(value, x, y) {
      const { width } = this.measureText(value);
      const left = x - (this.textAlign === 'right' ? width : this.textAlign === 'center' ? width / 2 : 0);
      text.push({ value, left, right: left + width, y });
    },
  };
  const long = '很长的中文资讯标题'.repeat(20);
  card(ctx, { x: 0, y: 0, w: 160, h: 160 }, THEME, { title: long, meta: '状态保留' });
  assert.equal(text.at(-1).value, '状态保留');
  assert.equal(text.at(-2).value, '…');
  assert.ok(text.at(-2).right < text.at(-1).left);
  text.length = 0;

  const clock = t.mock.method(Date, 'now', () => 11999);
  const w = {
    id: 'news', type: 'news', cell: [0, 0, 1, 1],
    config: { sources: ['baidu', 'weibo'], rotate: '12', labels: { baidu: long } },
  };
  state.data.news = {
    baidu: [{ title: long, hot: 12345 }], weibo: [{ title: '第二个来源' }],
    fetchedAt: 1000, stale: true,
  };
  tiles.set(w.id, { width: 160, height: 160, getContext: () => ctx });
  renderTile(w);
  assert.deepEqual(calls, ['save', [0, 0, 160, 160], 'clip', 'restore']);
  const status = text.find(({ value }) => value.startsWith('更新'));
  const tab = text.find(({ value }) => value.startsWith('很'));
  assert.ok(tab.right < status.left);
  const hot = text.find(({ value }) => value === '12345');
  const title = text.find(({ y, left }) => y === hot.y && left > 20 && left < hot.left);
  assert.ok(title.right < hot.left);
  assert.ok(title.value.endsWith('…'));

  clock.mock.mockImplementation(() => 12000);
  text.length = 0;
  renderTile(w);
  assert.ok(text.some(({ value }) => value === '第二个来源'));
  assert.ok(!text.some(({ value }) => value === '12345'));
  tiles.delete(w.id);
});
