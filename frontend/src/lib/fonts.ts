/**
 * Japanese glyphs for the text font, loaded only when a page shows Japanese.
 *
 * Zen Kaku Gothic New's Japanese subset is about 120 slices per weight, and
 * their @font-face rules alone made the main stylesheet ~500 KB. The app
 * starts with the Latin slices (main.tsx); the first time a message or the
 * composer contains Japanese, this adds the Japanese rules (a separate CSS
 * file, cached afterwards). Until then Japanese falls back to the system's
 * Japanese font (--font-sans: Yu Gothic UI, Hiragino Sans).
 */

const JAPANESE = /[　-ヿ㐀-䶿一-鿿豈-﫿ｦ-ﾟ]/;

let requested = false;

export function hasJapanese(text: string): boolean {
  return JAPANESE.test(text);
}

/** Load the Japanese slices once, the first time `text` contains Japanese. */
export function ensureJapaneseFont(text: string): void {
  if (requested || !text || !hasJapanese(text)) return;
  requested = true;
  // The full weight files: Japanese split into unicode-range slices, so the browser downloads only the
  // slices a page uses. (fontsource's japanese-*.css is one whole font with no unicode-range: it would
  // download megabytes and take over the Latin glyphs too.)
  Promise.all([
    import('@fontsource/zen-kaku-gothic-new/400.css'),
    import('@fontsource/zen-kaku-gothic-new/500.css'),
    import('@fontsource/zen-kaku-gothic-new/700.css'),
  ]).catch(() => {
    requested = false; // offline or a failed chunk: try again next time
  });
}
