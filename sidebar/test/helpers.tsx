import { render, within } from '@testing-library/react';
import type { ReactElement } from 'react';
import { itemKey, type SidebarData, type SidebarItem, type SidebarPins } from '../src/index.js';

export const ISSUES: SidebarItem[] = [
  {
    source: 'jira',
    id: 'PROJ-123',
    label: 'PROJ-123: Fix login redirect',
    url: 'https://jira.example.com/browse/PROJ-123',
    meta: { priority: 'High' },
    subtitle: 'In Progress · High',
    group: 'Assigned to me',
  },
  {
    source: 'jira',
    id: 'PROJ-124',
    label: 'PROJ-124: Update onboarding copy',
    url: 'https://jira.example.com/browse/PROJ-124',
    group: 'Watching',
  },
];

export const DOCS: SidebarItem[] = [
  { source: 'docs', id: '1', label: 'Release checklist', url: 'https://docs.example.com/1' },
];

/** An in-memory host: what a host application implements on top of its own backend. */
export function makeHost(initialPins: SidebarItem[] = []) {
  const store = new Map(initialPins.map((pin) => [itemKey(pin), pin]));

  const data = {
    listSources: vi.fn<SidebarData['listSources']>(async () => [
      { id: 'jira', label: 'Jira', connected: true },
      { id: 'docs', label: 'Docs', connected: true },
      { id: 'mail', label: 'Mail', connected: false },
    ]),
    search: vi.fn<SidebarData['search']>(async (source, query) => {
      const all = source === 'jira' ? ISSUES : source === 'docs' ? DOCS : [];
      const q = query.toLowerCase();
      return q ? all.filter((item) => item.label.toLowerCase().includes(q)) : all;
    }),
    getItem: vi.fn<SidebarData['getItem']>(async (source, id) => {
      const found = [...ISSUES, ...DOCS].find((item) => item.source === source && item.id === id);
      if (!found) throw new Error('Not found');
      return {
        ...found,
        fields: [{ label: 'Status', value: 'In Progress' }],
        body: 'Users land on a blank page after signing in.',
      };
    }),
  } satisfies SidebarData;

  const pins = {
    getPins: vi.fn<SidebarPins['getPins']>(async () => [...store.values()]),
    onPin: vi.fn(async (item: SidebarItem) => {
      store.set(itemKey(item), item);
    }),
    onUnpin: vi.fn(async (item: SidebarItem) => {
      store.delete(itemKey(item));
    }),
    onToggleUse: vi.fn<(item: SidebarItem, on: boolean) => void>(),
  } satisfies SidebarPins;

  return { data, pins, store };
}

/** Render and return queries bound to the sidebar's shadow root, where all of its content lives. */
export function renderInShadow(ui: ReactElement) {
  const view = render(ui);
  const host = view.container.firstElementChild as HTMLElement;
  const root = host.shadowRoot;
  const content = root?.querySelector<HTMLElement>('.panel');
  if (!root || !content) throw new Error('The sidebar did not render into a shadow root.');
  return { ...view, host, root, panel: within(content) };
}
