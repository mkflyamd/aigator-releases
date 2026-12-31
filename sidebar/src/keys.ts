import type { SidebarItem } from './types.js';

/**
 * The identity of an item across sources: `<source>::<id>`. Item ids are only unique within
 * their source, so pins and "in use" state are keyed by this, never by the bare id.
 */
export function itemKey(item: Pick<SidebarItem, 'source' | 'id'>): string {
  return `${item.source}::${item.id}`;
}
