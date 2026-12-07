import { describe, expect, it } from 'vitest';
import { hasJapanese } from './fonts';

describe('hasJapanese', () => {
  it('finds kana and kanji', () => {
    expect(hasJapanese('こんにちは')).toBe(true);
    expect(hasJapanese('カタカナ')).toBe(true);
    expect(hasJapanese('承認してください')).toBe(true);
    expect(hasJapanese('price ｶﾀｶﾅ')).toBe(true);
  });

  it('ignores Latin, accents, Cyrillic and symbols', () => {
    expect(hasJapanese('Reittiä routes your question')).toBe(false);
    expect(hasJapanese('Привет, ₹1,200 — “quotes” → arrows')).toBe(false);
    expect(hasJapanese('')).toBe(false);
  });
});
