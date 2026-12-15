import { describe, expect, it } from 'vitest';
import { nextTheme, paletteOf, resolveTheme } from './useTheme';

describe('themes', () => {
  it('shows Kumo as the light look with its own palette', () => {
    expect(resolveTheme('kumo')).toBe('light');
    expect(paletteOf('kumo')).toBe('kumo');
    expect(paletteOf('light')).toBeNull();
    expect(paletteOf('dark')).toBeNull();
    expect(resolveTheme('dark')).toBe('dark');
  });

  it('cycles system → Washi → Kumo → Tsukimi → system', () => {
    expect(nextTheme('system')).toBe('light');
    expect(nextTheme('light')).toBe('kumo');
    expect(nextTheme('kumo')).toBe('dark');
    expect(nextTheme('dark')).toBe('system');
  });
});
