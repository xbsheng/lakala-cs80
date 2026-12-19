// 设备像素推送：把每个格子的 canvas 拼成整帧 800×1280，只发脏的 32×16 tile。
import { CELL, H, ROWS, W, api, activePage, loadPageModule, state, postBinary } from './core.js';
import { THEME } from './widgets.js';

const TW = 32;
const TH = 16;
// 上限：patch 很小，5 s 足够；整帧 2 MB 在 USB 全速（12 Mbps）下本身就要 1.5~2.5 s，
// 再算上固件 LZ4 重试，给 30 s。fetch 永远必须有上限，否则一次卡住 = 整页停摆。
const PATCH_TIMEOUT = 5000;
const FULL_TIMEOUT = 30000;

export class Pusher {
  constructor({ editOnly = false } = {}) {
    this.canvas = document.createElement('canvas');
    this.canvas.width = W;
    this.canvas.height = H;
    this.ctx = this.canvas.getContext('2d', { willReadFrequently: true });
    this.prev = null;
    this.prevSeq = null;
    this.revision = 0;
    this.fullNeeded = true;
    this.busy = false;
    this.editOnly = editOnly;
    this.userPaused = false;
    this.saverActive = false;
    this.interacting = false;
    this.clientId = editOnly ? null : Array.from(crypto.getRandomValues(new Uint8Array(16)),
      (n) => n.toString(16).padStart(2, '0')).join('');
    this.lease = null;
    this.source = null;
    this.onSource = null;
    this.session = null;
    this.stats = { wire: 0, ms: 0, tiles: 0, kind: '-' };
    this.onStats = null;
  }

  frameHeaders() {
    return { 'X-CS80-Session': this.session, 'X-CS80-Lease': this.lease };
  }

  markFull() {
    this.fullNeeded = true;
    this.revision++;
  }

  /** tiles: Map<widgetId, HTMLCanvasElement>（各自是设备像素尺寸） */
  async compose(tiles) {
    const ctx = this.ctx;
    const page = activePage();
    const theme = THEME;
    ctx.fillStyle = theme.bg || '#141519';
    ctx.fillRect(0, 0, W, H);
    if (!page) return;
    if (page.type === 'custom') {
      const mod = await loadPageModule(page);
      if (!mod || !mod.draw) {
        ctx.fillStyle = '#5a1d1d';
        ctx.fillRect(0, 0, W, H);
        ctx.fillStyle = '#ffd7d7';
        ctx.font = '400 24px -apple-system, sans-serif';
        ctx.fillText('自定义页面加载失败：' + (page.module || ''), 40, 60);
        return;
      }
      ctx.save();
      try {
        mod.draw(ctx, { w: W, h: H }, state.data[page.id], page.config || {}, theme);
      } catch (e) {
        console.error('[page draw]', page.module, e);
        ctx.fillStyle = '#5a1d1d';
        ctx.fillRect(0, 0, W, H);
        ctx.fillStyle = '#ffd7d7';
        ctx.font = '400 20px -apple-system, sans-serif';
        ctx.fillText('页面绘制报错：' + String(e).slice(0, 80), 40, 60);
      }
      ctx.restore();
      return;
    }
    if (page.type !== 'grid') {
      ctx.fillStyle = '#ffd7d7';
      ctx.font = '400 24px -apple-system, sans-serif';
      ctx.fillText(page.type === 'rust' ? '此画布需要 Rust renderer' : '不支持的画布类型', 40, 60);
      return;
    }
    for (const w of page.widgets) {
      const el = tiles.get(w.id);
      if (!el) continue;
      ctx.drawImage(el, w.cell[0] * CELL, w.cell[1] * CELL);
    }
  }

  toBgr565(rgba) {
    const out = new Uint16Array(W * H);
    for (let i = 0, j = 0; i < out.length; i++, j += 4) {
      out[i] = ((rgba[j + 2] & 0xf8) << 8) | ((rgba[j + 1] & 0xfc) << 3) | (rgba[j] >> 3);
    }
    return out;
  }

  diff(a, b) {
    const tiles = [];
    for (let ty = 0; ty * TH < H; ty++) {
      for (let tx = 0; tx * TW < W; tx++) {
        let dirty = false;
        const x0 = tx * TW;
        const y0 = ty * TH;
        for (let row = 0; row < TH && !dirty; row++) {
          let idx = (y0 + row) * W + x0;
          for (let k = 0; k < TW; k++, idx++) {
            if (a[idx] !== b[idx]) {
              dirty = true;
              break;
            }
          }
        }
        if (dirty) tiles.push([x0, y0]);
      }
    }
    return tiles;
  }

  async pushFull(rgba, headers) {
    const rgb = new Uint8Array(W * H * 3);
    for (let i = 0, j = 0, k = 0; i < W * H; i++, j += 4, k += 3) {
      rgb[k] = rgba[j];
      rgb[k + 1] = rgba[j + 1];
      rgb[k + 2] = rgba[j + 2];
    }
    return postBinary('/api/frame', rgb, FULL_TIMEOUT, headers);
  }

  async pushPatch(tiles, buf, headers) {
    const tileBytes = TW * TH * 2;
    const ab = new ArrayBuffer(4 + tiles.length * (4 + tileBytes));
    const dv = new DataView(ab);
    dv.setUint32(0, tiles.length, true);
    let off = 4;
    for (const [x, y] of tiles) {
      dv.setUint16(off, x, true);
      dv.setUint16(off + 2, y, true);
      off += 4;
      for (let row = 0; row < TH; row++) {
        const idx = (y + row) * W + x;
        for (let k = 0; k < TW; k++, off += 2) dv.setUint16(off, buf[idx + k], true);
      }
    }
    return postBinary('/api/patch', new Uint8Array(ab), PATCH_TIMEOUT, headers);
  }

  async tick(tiles) {
    if (this.busy || this.editOnly || !state.layout) return;
    this.busy = true;
    try {
      const status = await api('/api/push/claim', {
        method: 'POST',
        headers: { 'X-CS80-Source': 'browser', 'X-CS80-Client': this.clientId },
        signal: AbortSignal.timeout(PATCH_TIMEOUT),
      });
      if (status.lease !== this.lease || status.session !== this.session ||
          (status.pending === null && (status.need_full || status.completed !== this.prevSeq))) {
        this.markFull();
      }
      const sourceChanged = status.source !== this.source || Boolean(status.lease) !== Boolean(this.lease);
      this.source = status.source;
      this.lease = status.lease;
      this.session = status.session;
      if (sourceChanged && this.onSource) this.onSource();
      if (!status.lease || !status.ready || status.pending !== null ||
          this.userPaused || this.saverActive || this.interacting) return;
      const revision = this.revision;
      await this.compose(tiles);
      if (this.userPaused || this.saverActive || this.interacting || revision !== this.revision) return;
      const img = this.ctx.getImageData(0, 0, W, H).data;
      const buf = this.toBgr565(img);
      const t0 = performance.now();
      const headers = this.frameHeaders();
      const dirty = this.fullNeeded || !this.prev ? null : this.diff(this.prev, buf);
      if (dirty && !dirty.length) return;
      const patch = dirty && dirty.length <= 120;
      if (patch) headers['X-CS80-Base'] = String(this.prevSeq);
      const res = patch ? await this.pushPatch(dirty, buf, headers) : await this.pushFull(img, headers);
      if (res.queued && revision === this.revision) {
        this.prev = buf;
        this.prevSeq = res.accepted;
        this.fullNeeded = false;
      }
      this.stats = {
        wire: 0, ms: Math.round(performance.now() - t0), tiles: patch ? dirty.length : 0,
        kind: patch ? 'patch' : 'full', ok: res.queued,
      };
      if (this.onStats) this.onStats(this.stats);
    } catch (e) {
      if (this.onStats) this.onStats({ ...this.stats, kind: 'error', error: String(e) });
    } finally {
      this.busy = false;
    }
  }
}
