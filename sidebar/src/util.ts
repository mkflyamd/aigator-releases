import { useRef } from 'react';
import type { SidebarItem } from './types.js';

export type Status = 'loading' | 'ready' | 'error';

export function errorText(error: unknown): string {
  return error instanceof Error && error.message ? error.message : 'Something went wrong.';
}

export function asList<T>(value: unknown, method: string): T[] {
  if (!Array.isArray(value)) throw new TypeError(`${method}() must resolve to an array.`);
  return value as T[];
}

/** Only web links are offered; a host that passes through raw data cannot inject other schemes. */
export function webUrl(url: string | undefined | null): string | null {
  return url && /^https?:\/\//i.test(url) ? url : null;
}

/** The plain item, without what `getItem` added, so hosts always receive the same shape. */
export function toItem(item: SidebarItem): SidebarItem {
  const { source, id, label, url, meta, subtitle, group } = item;
  const plain: SidebarItem = { source, id, label };
  if (url !== undefined) plain.url = url;
  if (meta !== undefined) plain.meta = meta;
  if (subtitle !== undefined) plain.subtitle = subtitle;
  if (group !== undefined) plain.group = group;
  return plain;
}

/** Always-current value for callbacks, so a host may pass new objects on every render. */
export function useLatest<T>(value: T) {
  const ref = useRef(value);
  ref.current = value;
  return ref;
}
