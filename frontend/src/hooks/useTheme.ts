import { useCallback, useEffect, useState } from 'react';

/** Day is the Washi theme, night the Tsukimi theme; system follows the OS. */
export type ThemeChoice = 'system' | 'light' | 'dark';
const KEY = 'junction.theme';

export const THEME_LABEL: Record<ThemeChoice, string> = {
  system: 'Theme: follows your system',
  light: 'Theme: day (Washi)',
  dark: 'Theme: night (Tsukimi)',
};

function read(): ThemeChoice {
  try {
    const v = localStorage.getItem(KEY);
    return v === 'light' || v === 'dark' ? v : 'system';
  } catch {
    return 'system';
  }
}

function systemTheme(): 'light' | 'dark' {
  return typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

/** The theme actually shown: always "light" or "dark", so CSS and `dark:` utilities key off one attribute. */
export function resolveTheme(choice: ThemeChoice): 'light' | 'dark' {
  return choice === 'system' ? systemTheme() : choice;
}

export function useTheme() {
  const [choice, setChoice] = useState<ThemeChoice>(read);
  const [resolved, setResolved] = useState<'light' | 'dark'>(() => resolveTheme(read()));

  useEffect(() => {
    const apply = () => {
      const theme = resolveTheme(choice);
      document.documentElement.dataset.theme = theme;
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

  const cycle = useCallback(() => {
    setChoice((c) => (c === 'system' ? 'light' : c === 'light' ? 'dark' : 'system'));
  }, []);

  return { choice, resolved, setChoice, cycle };
}
