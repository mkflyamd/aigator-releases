// A stand-in host application: a chat with a message box, a dock of apps at the right-most edge
// (more apps than fit, so the dock scrolls), and the sidebar opening beside the dock for the app
// that was chosen. The host owns the data, the pins, what is "in use" and which view is open;
// the components only ask and report.
//
//   npm run demo                                        in-memory host (below)
//   AIGATOR_URL=http://127.0.0.1:8003 npm run demo      AI Gator's backend, through the adapter

import { StrictMode, useMemo, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createAIGatorHost } from '../src/adapters/aigator.js';
import {
  AIGatorDock,
  AIGatorSidebar,
  AIGatorSidebarProvider,
  itemKey,
  type DockView,
  type SidebarData,
  type SidebarItem,
  type SidebarPins,
  type SidebarSource,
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
    source: 'slack',
    id: 'C01',
    label: '#release-planning',
    subtitle: '12 new messages',
  },
  {
    source: 'docs',
    id: '43',
    label: 'Onboarding guide',
    url: 'https://docs.example.com/43',
    subtitle: 'People',
  },
  {
    source: 'notes',
    id: 'n1',
    label: 'Planning notes',
    url: 'https://notes.example.com/n1',
    subtitle: 'Edited today',
  },
];

const DOCS_LOGO = (
  <svg viewBox="0 0 24 24" fill="none" stroke="#7c3aed" strokeWidth="2" strokeLinejoin="round">
    <path d="M6 3h8l4 4v14H6z" />
    <path d="M14 3v4h4M9 12h6M9 16h6" />
  </svg>
);

// A mark in a single colour, as a host often has it: one file for light surfaces and one for
// dark ones. (Data URLs here, so the demo needs no network; a host passes its own file URLs.)
const mark = (colour: string) =>
  `data:image/svg+xml,${encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="${colour}" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V4l8 11 8-11v16"/></svg>`,
  )}`;
const NOTES_LOGO = { light: mark('#000000'), dark: mark('#ffffff') };

// Enough further apps that the dock has more entries than it has room for.
const MORE_APPS: SidebarSource[] = [
  ...['Confluence', 'Outlook', 'Teams', 'OneDrive'].map((label) => ({
    id: label.toLowerCase(),
    label,
    connected: true,
  })),
  ...['Calendar', 'Builds', 'Reviews', 'Alerts', 'Wiki'].map((label) => ({
    id: label.toLowerCase(),
    label,
    connected: true,
  })),
];

const TICKET_BODY = `## Summary
\`libfoo\` 2.6 is incompatible with \\*\\*urllib3 >= 2.0\\*\\*. Its generated REST layer calls \`getheaders()\` / \`getheader()\`, both **removed in urllib3 2.0**.
Net effect: the library cannot report \\*why\\* a call failed. See the [migration guide](https://docs.example.com/migration).

## Environment
|Component|Version|Installed from|Notes|
|---|---|---|---|
|libfoo|2.6|https://packages.example.com/simple/libfoo/|generated REST layer|
|urllib3|2.2.1|https://packages.example.com/simple/urllib3/|removed \`getheaders()\`|

## To reproduce
1. Install both packages
2. Run the snippet
   - with a wrong token
   - against any endpoint

\`\`\`python
client = libfoo.Client(token="aigator-fake-api-key")
client.projects.get("PROJ")  # AttributeError: 'HTTPResponse' object has no attribute 'getheaders'
\`\`\`

> Pinning urllib3 below 2.0 hides the problem; it does not fix it.

- [x] Reproduced
- [ ] Fix released

<script>alert('raw HTML in a body is shown as text')</script>`;

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function useMemoryHost() {
  const [connected, setConnected] = useState(false);
  const [stored, setStored] = useState<SidebarItem[]>([]);

  const data = useMemo<SidebarData>(
    () => ({
      async listSources() {
        await wait(150);
        return [
          // A well-known id: the logo is built in.
          { id: 'jira', label: 'Jira', connected: true },
          // The host's own logo, as an element. It is drawn inside the sidebar's shadow root.
          {
            id: 'docs',
            label: 'Docs',
            connected: true,
            searchPlaceholder: 'Search pages',
            icon: DOCS_LOGO,
          },
          // A light and a dark image: the one for the theme on screen is shown.
          { id: 'notes', label: 'Notes', connected: true, icon: NOTES_LOGO },
          { id: 'slack', label: 'Slack', connected: true },
          // No icon and not a well-known id: the first letter of the name.
          { id: 'mail', label: 'Mail', connected },
          ...MORE_APPS,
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
          // The first ticket's text is Markdown; everything else is plain text.
          ...(id === 'PROJ-123'
            ? { body: TICKET_BODY, bodyFormat: 'markdown' as const }
            : {
                body: 'Users land on a blank page after signing in.\n\nSteps:\n1. Sign out\n2. Sign in again',
              }),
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
  // Which view is open in the panel, if any. The dock sets it; the panel shows it.
  const [view, setView] = useState<DockView | null>(null);
  const [theme, setTheme] = useState<SidebarTheme>('auto');
  const [branded, setBranded] = useState(false);
  const [seeThrough, setSeeThrough] = useState(false);
  const [log, setLog] = useState('');

  const pins: SidebarPins = {
    ...host.pins,
    onToggleUse: (item, on) =>
      setChips((prev) => {
        const rest = prev.filter((chip) => itemKey(chip) !== itemKey(item));
        return on ? [...rest, item] : rest;
      }),
  };
  const onConnect = (source: SidebarSource) => {
    setLog(`The host would start sign-in for ${source.label}.`);
    // Returning the promise is all it takes: the apps are read again when it settles.
    return live ? undefined : memory.connect();
  };
  const look = [branded && 'branded', seeThrough && 'see-through'].filter(Boolean).join(' ');

  return (
    // One provider reads the host once; the panel and the dock below both use what it read.
    <AIGatorSidebarProvider data={host.data} pins={pins}>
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

        {/* The panel is only mounted while something is open, beside the dock. */}
        {view && (
          <AIGatorSidebar
            className={`slot ${look}`}
            view={view}
            inUse={chips.map(itemKey)}
            theme={theme}
            // The host's own control, styled by this page, shown in the sidebar's header.
            headerActions={
              <button type="button" onClick={() => setLog('The host would pop the panel out.')}>
                Pop out
              </button>
            }
            onClose={() => setView(null)}
            onConnect={onConnect}
            onOpenUrl={(url) => setLog(`The host would open ${url}`)}
          />
        )}

        <AIGatorDock
          className={`dock-slot ${look}`}
          active={view}
          onSelect={setView}
          onConnect={onConnect}
          theme={theme}
          // The host's own control, styled by this page, at the foot of the dock. It stays put
          // while the apps above it scroll.
          footer={
            <button
              type="button"
              className="dock-help"
              aria-label="About these apps"
              onClick={() => setLog('The host would say what these apps are.')}
            >
              ?
            </button>
          }
        />
      </div>
    </AIGatorSidebarProvider>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
