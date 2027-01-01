import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { act, fireEvent, render, waitFor } from '@testing-library/react';
import { AIGatorDock, AIGatorSidebar, type SidebarSource } from '../src/index.js';
import { builtinLogos } from '../src/builtinLogos.generated.js';
import { ISSUES, makeHost, renderInShadow } from './helpers.js';

const ICONS = join(import.meta.dirname, '..', '..', 'web', 'static', 'icons');

async function renderApps(sources: SidebarSource[], pinned = [] as typeof ISSUES) {
  const { data, pins } = makeHost(pinned);
  data.listSources.mockResolvedValue(sources);
  const view = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
  await view.panel.findByRole('list', { name: 'Apps' });
  /** The logo box of the app row with this name. */
  const logoOf = (name: string) => {
    const rows = [...view.root.querySelectorAll('ul[aria-label="Apps"] .row')];
    const row = rows.find((entry) => entry.querySelector('.row-label')?.textContent === name);
    return row!.querySelector<HTMLElement>('.avatar')!;
  };
  return { ...view, logoOf };
}

describe('app logos', () => {
  it('uses the artwork the desktop app ships, unchanged, for well-known apps', () => {
    const shipped = new Set(
      // Files only: the desktop app also keeps folders of icons there.
      readdirSync(ICONS, { withFileTypes: true })
        .filter((entry) => entry.isFile())
        .map((entry) => readFileSync(join(ICONS, entry.name)).toString('base64')),
    );
    expect(Object.keys(builtinLogos).sort()).toEqual([
      'confluence',
      'email',
      'jira',
      'onedrive',
      'outlook',
      'slack',
      'teams',
    ]);
    for (const [id, url] of Object.entries(builtinLogos)) {
      const [prefix, encoded] = url.split(',');
      expect(prefix).toBe('data:image/svg+xml;base64');
      expect(shipped.has(encoded!), `${id} is not a file in web/static/icons`).toBe(true);
    }
  });

  it('shows the host’s image, the host’s element, a built-in logo or a monogram', async () => {
    const { logoOf } = await renderApps([
      { id: 'tickets', label: 'Tickets', connected: true, icon: 'https://cdn.example.com/t.png' },
      {
        id: 'wiki',
        label: 'Wiki',
        connected: true,
        icon: (
          <svg viewBox="0 0 24 24" data-testid="host-logo">
            <circle cx="12" cy="12" r="10" />
          </svg>
        ),
      },
      { id: 'jira', label: 'Jira', connected: true },
      { id: 'notes', label: 'Notes', connected: false },
      { id: 'slack', label: 'Chat', connected: true, icon: null },
    ]);

    expect(logoOf('Tickets').querySelector('img')?.getAttribute('src')).toBe(
      'https://cdn.example.com/t.png',
    );
    // A host element is rendered as given, inside the shadow root.
    expect(logoOf('Wiki').querySelector('[data-testid="host-logo"] circle')).not.toBeNull();
    expect(logoOf('Jira').querySelector('img')?.getAttribute('src')).toBe(builtinLogos.jira);
    // No icon and not a well-known id: the first letter. `null` asks for that outright.
    expect(logoOf('Notes').textContent).toBe('N');
    expect(logoOf('Notes').querySelector('img')).toBeNull();
    expect(logoOf('Chat').textContent).toBe('C');
    // Logos are decoration: the app's name is the row's text.
    for (const name of ['Tickets', 'Wiki', 'Jira', 'Notes', 'Chat']) {
      expect(logoOf(name).getAttribute('aria-hidden')).toBe('true');
    }
  });

  it('falls back when an image does not load: host image, then built-in, then monogram', async () => {
    const { logoOf } = await renderApps([
      { id: 'jira', label: 'Jira', connected: true, icon: 'https://cdn.example.com/missing.png' },
    ]);

    fireEvent.error(logoOf('Jira').querySelector('img')!);
    expect(logoOf('Jira').querySelector('img')?.getAttribute('src')).toBe(builtinLogos.jira);
    fireEvent.error(logoOf('Jira').querySelector('img')!);
    expect(logoOf('Jira').querySelector('img')).toBeNull();
    expect(logoOf('Jira').textContent).toBe('J');
  });

  describe('with a light and a dark image', () => {
    const PAIR = {
      light: 'https://cdn.example.com/mark-black.svg',
      dark: 'https://cdn.example.com/mark-white.svg',
    };
    const NOTES: SidebarSource = { id: 'notes', label: 'Notes', connected: true, icon: PAIR };

    /** Stand in for the device setting that `theme="auto"` follows. */
    function device(dark: boolean) {
      const listeners = new Set<() => void>();
      const query = {
        matches: dark,
        addEventListener: (_: string, listener: () => void) => listeners.add(listener),
        removeEventListener: (_: string, listener: () => void) => listeners.delete(listener),
      };
      vi.stubGlobal('matchMedia', () => query);
      return {
        set(next: boolean) {
          query.matches = next;
          act(() => listeners.forEach((listener) => listener()));
        },
      };
    }
    afterEach(() => vi.unstubAllGlobals());

    async function logoFor(theme: 'auto' | 'light' | 'dark', source = NOTES) {
      const { data, pins } = makeHost();
      data.listSources.mockResolvedValue([source]);
      const panel = renderInShadow(<AIGatorSidebar data={data} pins={pins} theme={theme} />);
      await panel.panel.findByRole('list', { name: 'Apps' });
      const dockView = render(
        <AIGatorDock data={data} pins={pins} theme={theme} onSelect={vi.fn()} />,
      );
      const dockRoot = (dockView.container.firstElementChild as HTMLElement).shadowRoot!;
      await waitFor(() => expect(dockRoot.querySelector('.apps .entry')).not.toBeNull());
      const src = (root: ShadowRoot, selector: string) =>
        root.querySelector(`${selector} .avatar img`)?.getAttribute('src') ?? null;
      return {
        inSidebar: () => src(panel.root, 'ul[aria-label="Apps"]'),
        inDock: () => src(dockRoot, '.apps'),
        sidebarLogo: () => panel.root.querySelector<HTMLElement>('ul[aria-label="Apps"] .avatar')!,
      };
    }

    it('shows the image for the theme the host set', async () => {
      const light = await logoFor('light');
      expect(light.inSidebar()).toBe(PAIR.light);
      expect(light.inDock()).toBe(PAIR.light);

      const dark = await logoFor('dark');
      expect(dark.inSidebar()).toBe(PAIR.dark);
      expect(dark.inDock()).toBe(PAIR.dark);
    });

    it('follows the device with theme="auto", also when the device changes', async () => {
      const setting = device(true);
      const logo = await logoFor('auto');
      expect(logo.inSidebar()).toBe(PAIR.dark);
      expect(logo.inDock()).toBe(PAIR.dark);

      setting.set(false);
      expect(logo.inSidebar()).toBe(PAIR.light);
      expect(logo.inDock()).toBe(PAIR.light);
    });

    it('is light with theme="auto" where the device setting cannot be read', async () => {
      const logo = await logoFor('auto');
      expect(logo.inSidebar()).toBe(PAIR.light);
    });

    it('falls back like any other image when the one for the theme does not load', async () => {
      const logo = await logoFor('dark', { ...NOTES, id: 'jira', label: 'Jira' });
      expect(logo.inSidebar()).toBe(PAIR.dark);

      fireEvent.error(logo.sidebarLogo().querySelector('img')!);
      // Not the light image: on a dark panel that is the one that cannot be seen.
      expect(logo.inSidebar()).toBe(builtinLogos.jira);
      fireEvent.error(logo.sidebarLogo().querySelector('img')!);
      expect(logo.sidebarLogo().textContent).toBe('J');
    });

    it('falls back the same way when the pair has no image for the theme', async () => {
      // Host data that did not go through the type checker, such as a pair read from JSON.
      const half = { light: PAIR.light } as typeof PAIR;
      const logo = await logoFor('dark', { ...NOTES, icon: half });
      expect(logo.inSidebar()).toBeNull();
      expect(logo.sidebarLogo().textContent).toBe('N');
      expect(logo.inDock()).toBeNull();
    });

    it('is on the pinned rows of its app as well', async () => {
      const { data, pins } = makeHost([{ source: 'notes', id: 'n1', label: 'Planning notes' }]);
      data.listSources.mockResolvedValue([NOTES]);
      const { root } = renderInShadow(<AIGatorSidebar data={data} pins={pins} theme="dark" />);
      await waitFor(() =>
        expect(root.querySelector('ul[aria-label="Pinned"] .avatar img')?.getAttribute('src')).toBe(
          PAIR.dark,
        ),
      );
    });
  });

  it('puts the app’s logo on each pinned row, even for an app that is not listed', async () => {
    const { root } = await renderApps(
      [{ id: 'docs', label: 'Docs', connected: true }],
      [ISSUES[0]!],
    );
    const pinnedLogo = root.querySelector('ul[aria-label="Pinned"] .avatar img');
    expect(pinnedLogo?.getAttribute('src')).toBe(builtinLogos.jira);
  });
});
