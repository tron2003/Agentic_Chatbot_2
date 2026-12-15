import { useCallback, useEffect, useState } from 'react';

/**
 * Day is the Washi theme, night the Tsukimi theme; system follows the OS.
 * Kumo (雲, cloud) is a second day theme: clean white with one blue accent.
 *
 * The page keeps exactly two looks for CSS: data-theme="light" or "dark", which the
 * `dark:` utilities and the day/night marks key off. A palette changes only the colours
 * on top: Kumo is data-theme="light" plus data-palette="kumo" (see index.css).
 */
export type ThemeChoice = 'system' | 'light' | 'kumo' | 'dark';
export type Palette = 'kumo' | null;
const KEY = 'junction.theme';
const CHOICES: ThemeChoice[] = ['system', 'light', 'kumo', 'dark'];

export const THEME_LABEL: Record<ThemeChoice, string> = {
  system: 'Theme: follows your system',
  light: 'Theme: day (Washi)',
  kumo: 'Theme: day (Kumo)',
  dark: 'Theme: night (Tsukimi)',
};

function read(): ThemeChoice {
  try {
    const v = localStorage.getItem(KEY) as ThemeChoice | null;
    return v && v !== 'system' && CHOICES.includes(v) ? v : 'system';
  } catch {
    return 'system';
  }
}

function systemTheme(): 'light' | 'dark' {
  return typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

/** The theme actually shown: always "light" or "dark", so CSS and `dark:` utilities key off one attribute. */
export function resolveTheme(choice: ThemeChoice): 'light' | 'dark' {
  if (choice === 'system') return systemTheme();
  return choice === 'dark' ? 'dark' : 'light';
}

/** The colour palette over the light or dark look; null keeps the theme's own (Washi, Tsukimi). */
export function paletteOf(choice: ThemeChoice): Palette {
  return choice === 'kumo' ? 'kumo' : null;
}

/** The menu's theme button: system → Washi → Kumo → Tsukimi → system. */
export function nextTheme(choice: ThemeChoice): ThemeChoice {
  return CHOICES[(CHOICES.indexOf(choice) + 1) % CHOICES.length];
}

export function useTheme() {
  const [choice, setChoice] = useState<ThemeChoice>(read);
  const [resolved, setResolved] = useState<'light' | 'dark'>(() => resolveTheme(read()));

  useEffect(() => {
    const apply = () => {
      const theme = resolveTheme(choice);
      const root = document.documentElement;
      root.dataset.theme = theme;
      const palette = paletteOf(choice);
      if (palette) root.dataset.palette = palette;
      else delete root.dataset.palette;
      setResolved(theme);
    };
    apply();
    try {
      if (choice === 'system') localStorage.removeItem(KEY);
      else localStorage.setItem(KEY, choice);
    } catch {
      /* storage unavailable */
    }
    if (choice !== 'system') return;
    // Follow the OS while on "system": switching the OS to dark at sunset turns on the night theme.
    const media = window.matchMedia?.('(prefers-color-scheme: dark)');
    media?.addEventListener('change', apply);
    return () => media?.removeEventListener('change', apply);
  }, [choice]);

  const cycle = useCallback(() => setChoice(nextTheme), []);

  return { choice, resolved, setChoice, cycle };
}
