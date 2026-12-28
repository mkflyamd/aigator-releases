import { useSyncExternalStore } from 'react';
import type { SidebarTheme } from './types.js';

const DARK = '(prefers-color-scheme: dark)';

const media = () =>
  typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia(DARK)
    : null;

function subscribe(onChange: () => void) {
  const query = media();
  query?.addEventListener?.('change', onChange);
  return () => query?.removeEventListener?.('change', onChange);
}

/** The theme actually shown: `auto` follows the device, and keeps following it. */
export function useResolvedTheme(theme: SidebarTheme): 'light' | 'dark' {
  const deviceIsDark = useSyncExternalStore(
    subscribe,
    () => media()?.matches ?? false,
    () => false,
  );
  if (theme === 'auto') return deviceIsDark ? 'dark' : 'light';
  return theme;
}
