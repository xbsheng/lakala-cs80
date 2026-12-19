// 无设备浏览器取数回归：node --test panel/test_data_loop.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { setImmediate } from 'node:timers/promises';

test('slow requests, parameter edits and page switches keep browser fetches and cache bounded', async (t) => {
  globalThis.Image = class {};
  const { startDataLoop, state } = await import('./web/core.js');
  let now = 1_700_000_000_000;
  let poll;
  let nextTimer = 0;
  const timers = new Map();
  t.mock.method(Date, 'now', () => now);
  t.mock.method(globalThis, 'setInterval', (callback) => { poll = callback; });
  t.mock.method(globalThis, 'setTimeout', (callback, delay) => {
    const id = ++nextTimer;
    timers.set(id, { callback, due: now + delay });
    return id;
  });
  t.mock.method(globalThis, 'clearTimeout', (id) => timers.delete(id));
  const cacheKey = 'cs80:data:v2';
  const stored = new Map([[cacheKey, JSON.stringify([
    ['/api/data/weather?city=A', { city: 'A', fetchedAt: 1000, stale: false }],
  ])]]);
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: (key) => stored.get(key),
    setItem: (key, value) => stored.set(key, value),
    removeItem: (key) => stored.delete(key),
  } });
  const requests = [];
  const pending = new Map();
  let peak = 0;
  let externalPeak = 0;
  let external = 0;
  let timeOutB = false;
  t.mock.method(globalThis, 'fetch', (path, { signal }) => {
    requests.push(path);
    const url = new URL(path, 'http://localhost');
    const city = url.searchParams.get('city');
    if (city && city !== 'A' && !city.startsWith('slow-') && !(city === 'B' && timeOutB)) {
      return Promise.resolve(Response.json({ city, fetchedAt: 2000 }));
    }
    return new Promise((resolve, reject) => {
      const abort = () => finish(null);
      function finish(value) {
        signal.removeEventListener('abort', abort);
        pending.delete(path);
        if (city) external--;
        if (value === null) reject(signal.reason);
        else resolve(Response.json(value));
      }
      pending.set(path, finish);
      if (city) external++;
      peak = Math.max(peak, pending.size);
      externalPeak = Math.max(externalPeak, external);
      signal.addEventListener('abort', abort, { once: true });
    });
  });

  const weather = (id, city) => ({ id, type: 'weather', config: { city } });
  const a = weather('a', 'A');
  const same = weather('same', 'A');
  const grid = { id: 'grid', type: 'grid', widgets: [a, same,
    { id: 'system', type: 'system' }, { id: 'ha', type: 'ha', config: { entities: 'sensor.test' } },
  ] };
  const other = { id: 'other', type: 'grid', widgets: [] };
  const inactive = { id: 'stock', type: 'custom', config: { symbols: 'never-request' } };
  state.layout = { activePage: grid.id, pages: [grid, other, inactive] };
  const loop = startDataLoop(() => {});
  const tick = async (ms = 500) => {
    now += ms;
    for (const [id, { callback, due }] of timers) {
      if (now < due) continue;
      timers.delete(id);
      callback();
    }
    await setImmediate();
    await poll();
    await setImmediate();
  };
  const count = (city) => requests.filter((path) => path === '/api/data/weather?city=' + city).length;
  assert.equal(state.data.a.fetchedAt, 1000);
  assert.equal(state.data.same.fetchedAt, 1000);
  for (let i = 0; i < 5; i++) await tick();
  assert.equal(count('A'), 1);
  assert.equal(peak, 3);
  assert.equal(externalPeak, 1);
  for (const [path, finish] of pending) finish(path.includes('city=A') ? { city: 'A', fetchedAt: 1000 } : { fetchedAt: 1000 });
  await setImmediate();
  await tick();
  assert.equal(state.data.same.fetchedAt, 1000);

  grid.widgets = [a];
  for (let i = 0; i < 200; i++) {
    a.config.city = 'burst-' + i;
    loop.invalidate(a.id);
  }
  await setImmediate();
  await tick();
  await tick();
  assert.equal(state.data.a.city, 'burst-199');
  assert.equal(requests.filter((p) => p.includes('city=burst-')).length, 2);
  for (let i = 0; i < 80; i++) {
    a.config.city = 'slow-' + i;
    loop.invalidate(a.id);
    await tick();
    assert.ok(pending.size <= 1);
  }
  state.layout.activePage = other.id;
  await tick();
  assert.deepEqual(Object.keys(state.data), []);
  assert.equal(pending.size, 0);
  assert.ok(requests.filter((p) => p.includes('city=slow-')).length <= 80);
  assert.ok(!requests.some((p) => p.includes('never-request')));

  state.layout.activePage = grid.id;
  a.config.city = 'B';
  await tick();
  await tick();
  assert.equal(state.data.a.fetchedAt, 2000);
  timeOutB = true;
  await tick(600_000);
  assert.equal(count('B'), 2);
  await tick(30_000);
  await tick();
  assert.deepEqual(state.data.a, { city: 'B', fetchedAt: 2000, stale: true });
  await tick(13_000);
  assert.equal(count('B'), 2);
  timeOutB = false;
  await tick(2_000);
  await tick();
  assert.equal(count('B'), 3);
  assert.deepEqual(state.data.a, { city: 'B', fetchedAt: 2000, stale: false });

  for (let i = 0; i < 80; i++) {
    a.config.city = 'new-' + i;
    loop.invalidate(a.id);
    await setImmediate();
  }
  await tick(1000);
  const saved = JSON.parse(stored.get(cacheKey));
  assert.equal(saved.length, 64);
  assert.ok(stored.get(cacheKey).length <= 1_000_000);
  assert.deepEqual(saved.at(-1), ['/api/data/weather?city=new-79', {
    city: 'new-79', fetchedAt: 2000, stale: false,
  }]);
  assert.equal(peak, 3);
  assert.equal(externalPeak, 1);
});
