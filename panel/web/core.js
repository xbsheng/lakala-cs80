// 常量 + 状态 + API + 数据调度
import { WIDGETS, newsRotateSeconds } from './widgets.js';
import { resolveTheme } from './theme.js';

export const COLS = 5;
export const ROWS = 8;
export const CELL = 160;
export const W = COLS * CELL;
export const H = ROWS * CELL;

export const state = {
  layout: null,
  layoutRevision: null,
  data: {},          // widgetId -> 数据
  selected: null,    // widgetId
  zoom: 0.52,
  device: {},        // /api/status 的镜像
  session: null,
};

export async function api(path, opts) {
  const res = await fetch(path, opts);
  if (!res.ok) throw new Error(`${path} ${res.status}`);
  const type = res.headers.get('content-type') || '';
  return type.includes('json') ? res.json() : res;
}

export async function postBinary(path, body, timeout = 0, headers = {}) {
  const opts = { method: 'POST', headers: { 'Content-Type': 'application/octet-stream', ...headers }, body };
  // 没有超时的 fetch 会永远挂住 pusher.busy（host 被设备 ACK 卡住时就是这样），
  // 整页只能靠手刷。所有二进制推送都必须有上限。
  if (timeout) opts.signal = AbortSignal.timeout(timeout);
  return api(path, opts);
}

export async function postJson(path, obj) {
  return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(obj) });
}

let refreshData = () => {};

export async function loadLayout() {
  const { layoutRevision, ...layout } = await api('/api/layout');
  if (!layout.pages) layout.pages = [];
  state.layout = layout;
  state.layoutRevision = layoutRevision;
  await refreshData();
  return state.layout;
}

// ---------------- 数据本地缓存 ----------------
const DATA_CACHE = 'cs80:data:v2';
const CACHE_ENTRIES = 64;
const CACHE_CHARS = 1_000_000;
const ENTRY_CHARS = 200_000;
const FETCH_TIMEOUT = 30_000;
const RETRY = 15_000;

function loadDataCache() {
  try {
    const raw = localStorage.getItem(DATA_CACHE) || '[]';
    localStorage.removeItem('cs80:data:v1');
    if (raw.length > CACHE_CHARS) return new Map();
    return new Map(JSON.parse(raw).slice(-CACHE_ENTRIES)
      .filter(([path, value]) => typeof path === 'string' && hasStamp(value))
      .map(([path, value]) => [path, { value, completed: -Infinity, failed: false }]));
  } catch (e) {
    return new Map();
  }
}

function saveDataCache(cache) {
  try {
    const out = [];
    let size = 2;
    for (const [path, { value }] of [...cache].reverse()) {
      if (!hasStamp(value)) continue;
      const text = JSON.stringify([path, value]);
      if (text.length > ENTRY_CHARS || size + text.length + 1 > CACHE_CHARS) continue;
      size += text.length + 1;
      out.push(text);
    }
    localStorage.setItem(DATA_CACHE, '[' + out.reverse().join(',') + ']');
  } catch (e) {
    /* 配额满了就当没缓存，不影响显示 */
  }
}

export async function saveLayout(theme = state.layout.theme) {
  const pages = state.layout.pages.map((page) => {
    if (page.type !== 'grid' || !Array.isArray(page.widgets)) return page;
    const widgets = page.widgets.map((widget) => {
      if (widget.type !== 'news') return widget;
      return { ...widget, config: { ...widget.config, rotate: newsRotateSeconds(widget.config?.rotate) } };
    });
    return { ...page, widgets };
  });
  const { layoutRevision } = await api('/api/layout', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...state.layout, theme, pages }),
  });
  return layoutRevision;
}

export const pages = () => (state.layout ? state.layout.pages : []);
let themeConfig;
let theme = resolveTheme();
export function layoutTheme() {
  const config = state.layout?.theme;
  if (config !== themeConfig) {
    themeConfig = config;
    theme = resolveTheme(config);
  }
  return theme;
}
export const activePage = () => {
  if (!state.layout) return null;
  const find = (id) => state.layout.pages.find((p) => p.id === id);
  return find(state.layout.activePage) || state.layout.pages[0] || null;
};
export const gridPage = () => {
  const p = activePage();
  return p && p.type === 'grid' ? p : null;
};
export const widgetById = (id) => {
  const page = gridPage();
  return page ? page.widgets.find((w) => w.id === id) : null;
};

export async function setActivePage(id) {
  await postJson('/api/pages/active', { id });
}

const moduleCache = new Map();
/** 自定义页面模块（pages/xxx.js），带缓存；加载失败返回 null */
export async function loadPageModule(page) {
  if (!page || page.type !== 'custom') return null;
  const key = page.module || 'pages/stock.js';
  if (moduleCache.has(key)) return moduleCache.get(key);
  try {
    const mod = await import('./' + key.replace(/^\.?\//, ''));
    moduleCache.set(key, mod.default || mod);
  } catch (e) {
    console.error('[page module]', key, e);
    moduleCache.set(key, null);
  }
  return moduleCache.get(key);
}

export function touchWidget(w) {
  if (!w) return;
  const def = WIDGETS[w.type] || {};
  w.config = w.config || {};
  for (const [k, v] of Object.entries(def.config || {})) if (w.config[k] === undefined) w.config[k] = v;
}

function hasStamp(value) {
  return Number.isFinite(value?.fetchedAt);
}

function requestPath(need, config) {
  const query = new URLSearchParams(need.query?.(config) || {});
  query.sort();
  const params = query.toString();
  return '/api/data/' + need.kind + (params ? '?' + params : '');
}

function isExternal(path) {
  return /^\/api\/data\/(portfolio|news|weather|stock|minute|crypto|github|kline|holiday)(\?|$)/.test(path);
}

/** 活动页共用按请求键缓存的数据，取数在后台完成。 */
export function startDataLoop(onChange) {
  const cache = loadDataCache();
  const running = new Map();
  let cacheTimer = null;
  let ticking = false;

  async function fetchData(path) {
    const controller = new AbortController();
    const work = { controller, abandoned: false, external: isExternal(path) };
    running.set(path, work);
    const timer = setTimeout(() => controller.abort(), FETCH_TIMEOUT);
    let value;
    try {
      value = await api(path, { signal: controller.signal });
    } catch (err) {
      value = { error: String(err), stale: true };
    } finally {
      clearTimeout(timer);
      running.delete(path);
    }
    if (work.abandoned) return;

    const failed = value?.stale === true;
    if (failed && !hasStamp(value) && hasStamp(cache.get(path)?.value)) {
      value = { ...cache.get(path).value, stale: true };
    } else if (!failed && value && typeof value === 'object' && !Array.isArray(value)) {
      value = { ...value, fetchedAt: value.fetchedAt ?? Date.now(), stale: false };
    }
    cache.delete(path);
    cache.set(path, { value, completed: Date.now(), failed });
    if (cache.size > CACHE_ENTRIES) cache.delete(cache.keys().next().value);
    if (cacheTimer === null) {
      cacheTimer = setTimeout(() => {
        cacheTimer = null;
        saveDataCache(cache);
      }, 800);
    }
  }

  async function tick() {
    if (ticking) return;
    ticking = true;
    try {
      const page = activePage();
      let targets = [];
      if (page?.type === 'grid') {
        targets = (page.widgets || []).map((w) => [w, WIDGETS[w.type]?.needs]);
      } else if (page?.type === 'custom') {
        const key = page.module;
        const mod = await loadPageModule(page);
        if (page !== activePage() || key !== page.module) return;
        targets = [[page, mod?.needs]];
      }

      const previous = state.data;
      const data = Object.create(null);
      const paths = new Set();
      const due = new Map();
      const changed = [];
      const now = Date.now();
      for (const [target, need] of targets) {
        if (!need) continue;
        const config = target.config || {};
        const path = requestPath(need, config);
        const entry = cache.get(path);
        const value = entry?.value;
        paths.add(path);
        if (value !== undefined) data[target.id] = value;
        if (value !== previous[target.id]) changed.push(target);
        if (need.when && !need.when(config) && hasStamp(value)) continue;
        const ttl = typeof need.ttl === 'function' ? need.ttl(config, value) : (need.ttl ?? 60000);
        const completed = entry?.completed ?? -Infinity;
        if (now - completed >= (entry?.failed ? RETRY : ttl)) due.set(path, completed);
      }

      state.data = data;
      for (const target of changed) onChange(target);
      const slots = { external: 1, local: 2 };
      for (const [path, work] of running) {
        slots[work.external ? 'external' : 'local']--;
        if (!paths.has(path) && !work.abandoned) {
          work.abandoned = true;
          work.controller.abort();
        }
      }
      // 从未取过和最早取过的键优先，短 TTL 的组件不会把其他组件饿死。
      for (const [path] of [...due].sort((a, b) => a[1] - b[1])) {
        const lane = isExternal(path) ? 'external' : 'local';
        if (slots[lane] <= 0 || running.has(path)) continue;
        slots[lane]--;
        void fetchData(path);
      }
    } finally {
      ticking = false;
    }
  }
  refreshData = tick;
  tick();
  setInterval(tick, 500);
  function refresh(target) {
    const need = WIDGETS[target.type]?.needs;
    if (!need) return;
    const entry = cache.get(requestPath(need, target.config || {}));
    if (entry) entry.completed = -Infinity;
    return tick();
  }

  return { invalidate: tick, invalidatePage: tick, refresh };
}

/** 设备镜像状态轮询；session 变化（sidecar 重连）时回调，用于整帧重推 */
export function startStatusLoop(onStatus) {
  async function tick() {
    try {
      const st = await api('/api/status');
      state.device = st;
      onStatus(st);
    } catch (e) {
      state.device = { device: 'host-down', error: String(e) };
      onStatus(state.device);
    }
  }
  tick();
  setInterval(tick, 2000);
}
