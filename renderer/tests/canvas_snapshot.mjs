import { activePage, loadLayout, startDataLoop, state } from '/core.js';
import { renderTile, tiles } from '/editor.js';
import { Pusher } from '/pusher.js';

export async function snapshot(expectedData) {
  const face = await new FontFace('CS80 Fixture', 'url(/fixture-font.otf)').load();
  document.fonts.add(face);
  await document.fonts.ready;
  // Use one exact OpenType file for both families, as in Skia's --font-file.
  const ctx = CanvasRenderingContext2D.prototype;
  const { set } = Object.getOwnPropertyDescriptor(ctx, 'font');
  Object.defineProperty(ctx, 'font', {
    set(value) {
      const sizeAndWeight = value.match(/^\d+ [\d.]+px /);
      if (!sizeAndWeight) throw new Error(`Unexpected canvas font ${value}`);
      set.call(this, `${sizeAndWeight[0]}"CS80 Fixture"`);
    },
  });

  await loadLayout();
  const page = activePage();
  if (expectedData.length) {
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error(`Waiting for ${expectedData}`)), 8000);
      startDataLoop(() => {
        if (expectedData.every(id => state.data[id]?.fetchedAt === Date.now() - 5000)) {
          clearTimeout(timeout);
          resolve();
        }
      });
    });
  }

  for (const widget of page.widgets ?? []) {
    tiles.set(widget.id, document.createElement('canvas'));
    renderTile(widget);
  }
  const pusher = new Pusher({ editOnly: true });
  await pusher.compose(tiles);
  return pusher.canvas.toDataURL('image/png').split(',')[1];
}
