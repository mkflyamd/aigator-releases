import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fireEvent } from '@testing-library/react';
import { AIGatorSidebar, type SidebarSource } from '../src/index.js';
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
      readdirSync(ICONS).map((file) => readFileSync(join(ICONS, file)).toString('base64')),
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

  it('puts the app’s logo on each pinned row, even for an app that is not listed', async () => {
    const { root } = await renderApps(
      [{ id: 'docs', label: 'Docs', connected: true }],
      [ISSUES[0]!],
    );
    const pinnedLogo = root.querySelector('ul[aria-label="Pinned"] .avatar img');
    expect(pinnedLogo?.getAttribute('src')).toBe(builtinLogos.jira);
  });
});
