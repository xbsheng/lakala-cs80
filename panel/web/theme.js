import palettes from './themes.json' with { type: 'json' };

export const THEME = Object.freeze(palettes.default);
export const THEME_PRESETS = Object.freeze({
  default: THEME,
  forest: Object.freeze(palettes.forest),
});

// Use the same opaque RGB format in Canvas and Skia.
export function resolveTheme(config) {
  if (!config || typeof config !== 'object') return THEME;
  const theme = { ...THEME };
  for (const key of Object.keys(THEME)) {
    const value = config[key];
    if (typeof value === 'string' && value.length === 7 && /^#[0-9a-f]{6}$/i.test(value)) {
      theme[key] = value.toLowerCase();
    }
  }
  return theme;
}
