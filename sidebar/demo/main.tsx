// A stand-in host application: a chat with a message box on the left, the sidebar on the right.
// The host owns the data, the pins and what is "in use"; the sidebar only asks and reports.
//
//   npm run demo                                        in-memory host (below)
//   AIGATOR_URL=http://127.0.0.1:8003 npm run demo      AI Gator's backend, through the adapter

import { StrictMode, useMemo, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createAIGatorHost } from '../src/adapters/aigator.js';
import {
  AIGatorSidebar,
  itemKey,
  type SidebarData,
  type SidebarItem,
  type SidebarPins,
  type SidebarTheme,
} from '../src/index.js';

const ITEMS: SidebarItem[] = [
  {
    source: 'jira',
    id: 'PROJ-123',
    label: 'PROJ-123: Fix login redirect',
    url: 'https://jira.example.com/browse/PROJ-123',
    subtitle: 'In Progress · High',
    group: 'Assigned to me',
  },
  {
    source: 'jira',
    id: 'PROJ-124',
    label: 'PROJ-124: Update onboarding copy',
    url: 'https://jira.example.com/browse/PROJ-124',
    subtitle: 'To Do · Medium',
    group: 'Assigned to me',
  },
  {
    source: 'jira',
    id: 'PROJ-98',
    label: 'PROJ-98: Search results load slowly on large projects',
    url: 'https://jira.example.com/browse/PROJ-98',
    subtitle: 'In Review · Low',
    group: 'Watching',
  },
  {
    source: 'docs',
    id: '42',
    label: 'Release checklist',
    url: 'https://docs.example.com/42',
    subtitle: 'Engineering',
  },
  {
    source: 'docs',
    id: '43',
    label: 'Onboarding guide',
    url: 'https://docs.example.com/43',
    subtitle: 'People',
  },
];

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function useMemoryHost() {
  const [connected, setConnected] = useState(false);
  const [stored, setStored] = useState<SidebarItem[]>([]);

  const data = useMemo<SidebarData>(
    () => ({
      async listSources() {
        await wait(150);
        return [
          { id: 'jira', label: 'Jira', connected: true },
          { id: 'docs', label: 'Docs', connected: true, searchPlaceholder: 'Search pages' },
          { id: 'mail', label: 'Mail', connected },
        ];
      },
      async search(source, query) {
        await wait(200);
        const q = query.toLowerCase();
        return ITEMS.filter(
          (item) => item.source === source && (!q || item.label.toLowerCase().includes(q)),
        );
      },
      async getItem(source, id) {
        await wait(200);
        const item = ITEMS.find((entry) => entry.source === source && entry.id === id);
        if (!item) throw new Error('This item no longer exists.');
        return {
          ...item,
          fields: [
            { label: 'Owner', value: 'Sam Example' },
            { label: 'Updated', value: 'Yesterday' },
          ],
          body: 'Users land on a blank page after signing in.\n\nSteps:\n1. Sign out\n2. Sign in again',
        };
      },
    }),
    [connected],
  );

  const pins = useMemo<SidebarPins>(
    () => ({
      getPins: async () => stored,
      onPin: async (item) => setStored((prev) => [...prev, item]),
      onUnpin: async (item) =>
        setStored((prev) => prev.filter((pin) => itemKey(pin) !== itemKey(item))),
    }),
    [stored],
  );

  /** A sign-in that takes a moment. The sidebar asks for the apps again when it is over. */
  const connect = async () => {
    await wait(800);
    setConnected(true);
  };

  return { data, pins, connect };
}

/** The demo host's own fetch: it adds the CSRF header, as AI Gator's page does for its calls. */
function hostFetch(): typeof fetch {
  let token: Promise<string> | null = null;
  return async (input, init = {}) => {
    const method = (init.method ?? 'GET').toUpperCase();
    if (method === 'GET') return fetch(input, init);
    token ??= fetch('/api/csrf')
      .then((response) => response.json())
      .then((body: { csrf_token?: string }) => body.csrf_token ?? '');
    const headers = new Headers(init.headers);
    headers.set('X-CSRF-Token', await token);
    return fetch(input, { ...init, headers });
  };
}

function App() {
  const live = import.meta.env.VITE_AIGATOR === '1';
  const memory = useMemoryHost();
  const aigator = useMemo(() => (live ? createAIGatorHost({ fetch: hostFetch() }) : null), [live]);
  const host = aigator ?? memory;

  // The chips in the message box. This state is the host's; the sidebar mirrors it.
  const [chips, setChips] = useState<SidebarItem[]>([]);
  const [theme, setTheme] = useState<SidebarTheme>('auto');
  const [branded, setBranded] = useState(false);
  const [seeThrough, setSeeThrough] = useState(false);
  const [open, setOpen] = useState(true);
  const [log, setLog] = useState('');

  const pins: SidebarPins = {
    ...host.pins,
    onToggleUse: (item, on) =>
      setChips((prev) => {
        const rest = prev.filter((chip) => itemKey(chip) !== itemKey(item));
        return on ? [...rest, item] : rest;
      }),
  };

  return (
    <div className="app">
      <main className="chat">
        <h1>Host application {live ? '(AI Gator backend)' : '(in-memory data)'}</h1>
        <div className="bar">
          Theme
          {(['auto', 'light', 'dark'] as const).map((value) => (
            <label key={value}>
              <input
                type="radio"
                name="theme"
                checked={theme === value}
                onChange={() => setTheme(value)}
              />{' '}
              {value}
            </label>
          ))}
          <label>
            <input type="checkbox" checked={branded} onChange={() => setBranded(!branded)} /> host
            colours
          </label>
          <label>
            <input
              type="checkbox"
              checked={seeThrough}
              onChange={() => setSeeThrough(!seeThrough)}
            />{' '}
            see-through panel
          </label>
          {!open && (
            <button type="button" onClick={() => setOpen(true)}>
              Show sidebar
            </button>
          )}
        </div>
        <p>{log}</p>
        <div className="composer" aria-label="Message box">
          {chips.map((chip) => (
            <span className="chip" key={itemKey(chip)}>
              {chip.label}
              <button
                type="button"
                aria-label={`Remove ${chip.label}`}
                onClick={() => setChips((prev) => prev.filter((entry) => entry !== chip))}
              >
                ×
              </button>
            </span>
          ))}
          Ask something…
        </div>
      </main>
      {open && (
        <AIGatorSidebar
          className={['slot', branded && 'branded', seeThrough && 'see-through']
            .filter(Boolean)
            .join(' ')}
          data={host.data}
          pins={pins}
          inUse={chips.map(itemKey)}
          theme={theme}
          // The host's own control, styled by this page, shown in the sidebar's header.
          headerActions={
            <button type="button" onClick={() => setLog('The host would pop the panel out.')}>
              Pop out
            </button>
          }
          onClose={() => setOpen(false)}
          onConnect={(source) => {
            setLog(`The host would start sign-in for ${source.label}.`);
            // Returning the promise is all it takes: the sidebar re-reads the apps when it settles.
            return live ? undefined : memory.connect();
          }}
          onOpenUrl={(url) => setLog(`The host would open ${url}`)}
        />
      )}
    </div>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
