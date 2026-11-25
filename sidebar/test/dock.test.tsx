import { act, render, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState, type ReactElement } from 'react';
import {
  AIGatorDock,
  AIGatorSidebar,
  AIGatorSidebarProvider,
  type DockView,
  type SidebarView,
} from '../src/index.js';
import { builtinLogos } from '../src/builtinLogos.generated.js';
import { ISSUES, makeHost } from './helpers.js';

/** Render a dock and return queries bound to its shadow root, where the toolbar lives. */
function renderDock(ui: ReactElement) {
  const view = render(ui);
  const host = view.container.firstElementChild as HTMLElement;
  const toolbar = host.shadowRoot!.querySelector<HTMLElement>('.dock')!;
  return { ...view, host, root: host.shadowRoot!, dock: within(toolbar), toolbar };
}

const pressed = (el: HTMLElement) => el.getAttribute('aria-pressed');

describe('AIGatorDock', () => {
  it('is a vertical toolbar with the pinned list and one named, logoed entry per app', async () => {
    const { data, pins } = makeHost([ISSUES[0]!]);
    const { dock, toolbar } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} />,
    );
    const jira = await dock.findByRole('button', { name: 'Jira' });

    expect(toolbar.getAttribute('role')).toBe('toolbar');
    expect(toolbar.getAttribute('aria-orientation')).toBe('vertical');
    expect(toolbar.getAttribute('aria-label')).toBe('Apps');
    // The name is the accessible label and the tooltip; the logo is decoration.
    expect(jira.getAttribute('data-tip')).toBe('Jira');
    expect(jira.querySelector('img')?.getAttribute('src')).toBe(builtinLogos.jira);
    expect(dock.getByRole('button', { name: 'Docs' }).querySelector('.avatar')?.textContent).toBe(
      'D',
    );
    // The pinned entry carries the count, in its name and as a badge.
    const pinnedEntry = dock.getByRole('button', { name: 'Pinned, 1 item' });
    expect(pinnedEntry.querySelector('.badge')?.textContent).toBe('1');
    expect(dock.getAllByRole('button').map((entry) => entry.getAttribute('aria-label'))).toEqual([
      'Pinned, 1 item',
      'Jira',
      'Docs',
      'Mail, not connected',
    ]);
  });

  it('asks the host to open the chosen view, and to close it when the active entry is chosen', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onSelect = vi.fn();
    const ui = (active: SidebarView | null) => (
      <AIGatorDock data={data} pins={pins} active={active} onSelect={onSelect} />
    );
    const { dock, rerender } = renderDock(ui(null));
    const jira = await dock.findByRole('button', { name: 'Jira' });
    expect(pressed(jira)).toBe('false');

    await user.click(jira);
    expect(onSelect).toHaveBeenLastCalledWith({ source: 'jira' });
    // The dock marks nothing by itself; the host says what is open.
    expect(pressed(dock.getByRole('button', { name: 'Jira' }))).toBe('false');

    rerender(ui({ source: 'jira' }));
    expect(pressed(dock.getByRole('button', { name: 'Jira' }))).toBe('true');
    expect(pressed(dock.getByRole('button', { name: 'Docs' }))).toBe('false');
    expect(pressed(dock.getByRole('button', { name: 'Pinned' }))).toBe('false');

    await user.click(dock.getByRole('button', { name: 'Docs' }));
    expect(onSelect).toHaveBeenLastCalledWith({ source: 'docs' });
    await user.click(dock.getByRole('button', { name: 'Jira' }));
    expect(onSelect).toHaveBeenLastCalledWith(null);

    rerender(ui('pins'));
    expect(pressed(dock.getByRole('button', { name: 'Pinned' }))).toBe('true');
    await user.click(dock.getByRole('button', { name: 'Pinned' }));
    expect(onSelect).toHaveBeenLastCalledWith(null);
    rerender(ui(null));
    await user.click(dock.getByRole('button', { name: 'Pinned' }));
    expect(onSelect).toHaveBeenLastCalledWith('pins');
  });

  it('starts the host’s sign-in for an app that is not connected, then opens it like any other', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onSelect = vi.fn();
    let signedIn!: () => void;
    const onConnect = vi.fn(() => new Promise<void>((resolve) => (signedIn = resolve)));
    const { dock } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={onSelect} onConnect={onConnect} />,
    );
    const mail = await dock.findByRole('button', { name: 'Mail, not connected' });
    expect(mail.hasAttribute('data-off')).toBe(true);
    expect(mail.getAttribute('data-tip')).toBe('Connect Mail');
    expect(mail.hasAttribute('aria-pressed')).toBe(false);

    await user.click(mail);
    expect(onConnect).toHaveBeenCalledWith({ id: 'mail', label: 'Mail', connected: false });
    expect(onSelect).not.toHaveBeenCalled();
    const busy = dock.getByRole('button', { name: 'Mail, connecting' });
    expect(busy.getAttribute('aria-busy')).toBe('true');
    await user.click(busy);
    expect(onConnect).toHaveBeenCalledTimes(1);

    data.listSources.mockResolvedValueOnce([{ id: 'mail', label: 'Mail', connected: true }]);
    await act(async () => signedIn());
    const connected = await dock.findByRole('button', { name: 'Mail' });
    expect(connected.hasAttribute('data-off')).toBe(false);
    await user.click(connected);
    expect(onSelect).toHaveBeenLastCalledWith({ source: 'mail' });
  });

  it('says on the entry why a connect failed', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onConnect = vi.fn(() => Promise.reject(new Error('Sign-in was cancelled')));
    const { dock, root } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} onConnect={onConnect} />,
    );
    await user.click(await dock.findByRole('button', { name: 'Mail, not connected' }));

    const failed = await dock.findByRole('button', {
      name: 'Mail, Could not connect Mail. Sign-in was cancelled',
    });
    expect(failed.hasAttribute('data-problem')).toBe(true);
    expect(root.querySelector('[role="alert"]')?.textContent).toBe(
      'Could not connect Mail. Sign-in was cancelled',
    );
  });

  it('cannot activate an app that is not connected when the host has no onConnect', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onSelect = vi.fn();
    const { dock } = renderDock(<AIGatorDock data={data} pins={pins} onSelect={onSelect} />);
    const mail = await dock.findByRole('button', { name: 'Mail, not connected' });

    expect(mail.getAttribute('aria-disabled')).toBe('true');
    expect(mail.getAttribute('data-tip')).toBe('Mail: not connected');
    await user.click(mail);
    expect(onSelect).not.toHaveBeenCalled();
  });

  it('is one tab stop, with the arrow keys, Home and End moving between entries', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onSelect = vi.fn();
    const { dock, root } = renderDock(<AIGatorDock data={data} pins={pins} onSelect={onSelect} />);
    await dock.findByRole('button', { name: 'Jira' });
    const names = () =>
      dock
        .getAllByRole('button')
        .filter((entry) => entry.tabIndex === 0)
        .map((entry) => entry.getAttribute('aria-label'));
    const focused = () => root.activeElement?.getAttribute('aria-label');
    expect(names()).toEqual(['Pinned']);

    // (Tab itself cannot be simulated into a shadow root here; focus the tab stop directly.)
    act(() => dock.getByRole('button', { name: 'Pinned' }).focus());
    expect(focused()).toBe('Pinned');
    await user.keyboard('{ArrowDown}');
    expect(focused()).toBe('Jira');
    expect(names()).toEqual(['Jira']);
    await user.keyboard('{End}');
    expect(focused()).toBe('Mail, not connected');
    await user.keyboard('{ArrowDown}');
    expect(focused()).toBe('Pinned');
    await user.keyboard('{ArrowUp}');
    expect(focused()).toBe('Mail, not connected');
    await user.keyboard('{Home}{ArrowDown}{ArrowDown}');
    expect(focused()).toBe('Docs');
    await user.keyboard('{Enter}');
    expect(onSelect).toHaveBeenLastCalledWith({ source: 'docs' });
    // The entry that was left stays the tab stop, so tabbing back lands on it.
    expect(names()).toEqual(['Docs']);
  });

  it('offers a retry when the apps cannot be loaded', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    data.listSources.mockRejectedValueOnce(new Error('Backend is down'));
    const { dock } = renderDock(<AIGatorDock data={data} pins={pins} onSelect={vi.fn()} />);

    await user.click(
      await dock.findByRole('button', { name: 'Could not load apps. Backend is down Try again' }),
    );
    expect(await dock.findByRole('button', { name: 'Jira' })).toBeTruthy();
  });

  it('keeps its styles in its own shadow root and reads the theme from the outer element', async () => {
    const { data, pins } = makeHost();
    const { host, root, dock, toolbar } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} theme="dark" side="left" />,
    );
    await dock.findByRole('button', { name: 'Jira' });

    expect(host.dataset.theme).toBe('dark');
    expect(toolbar.classList.contains('left')).toBe(true);
    expect(document.querySelector('.dock')).toBeNull();
    expect(document.querySelectorAll('style')).toHaveLength(0);
    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText).join('\n');
    for (const name of ['bg', 'radius', 'icon-size', 'gap', 'indicator', 'border', 'padding']) {
      expect(rules).toContain(`--aigator-dock-${name}`);
    }
  });
});

describe('a dock and a sidebar placed apart', () => {
  /** A host layout: the dock at the edge, the panel mounted only while something is open. */
  function Host({ onConnect }: { onConnect?: () => unknown }) {
    const [view, setView] = useState<DockView | null>(null);
    return (
      <>
        <main data-slot="panel">
          {view && <AIGatorSidebar view={view} onClose={() => setView(null)} />}
        </main>
        <aside data-slot="dock">
          <AIGatorDock active={view} onSelect={setView} onConnect={onConnect} />
        </aside>
      </>
    );
  }
  const dockIn = (container: HTMLElement) =>
    within(
      container
        .querySelector('[data-slot="dock"]')!
        .firstElementChild!.shadowRoot!.querySelector<HTMLElement>('.dock')!,
    );
  const panelIn = (container: HTMLElement) => {
    const host = container.querySelector('[data-slot="panel"]')!.firstElementChild;
    return host ? within(host.shadowRoot!.querySelector<HTMLElement>('.panel')!) : null;
  };

  it('opens the app’s panel beside the dock, and closes it from either side', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { container } = render(
      <AIGatorSidebarProvider data={data} pins={pins}>
        <Host />
      </AIGatorSidebarProvider>,
    );
    const dock = dockIn(container);
    expect(panelIn(container)).toBeNull();

    await user.click(await dock.findByRole('button', { name: 'Jira' }));
    const panel = panelIn(container)!;
    expect(await panel.findByRole('button', { name: /^PROJ-123/ })).toBeTruthy();
    expect(panel.getByRole('heading', { level: 2 }).textContent).toBe('Jira');
    expect(pressed(dock.getByRole('button', { name: 'Jira' }))).toBe('true');

    // Choosing the active entry again closes the panel …
    await user.click(dock.getByRole('button', { name: 'Jira' }));
    expect(panelIn(container)).toBeNull();
    expect(pressed(dock.getByRole('button', { name: 'Jira' }))).toBe('false');

    // … and so does the panel's own Close button.
    await user.click(dock.getByRole('button', { name: 'Docs' }));
    await user.click(await panelIn(container)!.findByRole('button', { name: 'Close' }));
    expect(panelIn(container)).toBeNull();
    expect(pressed(dock.getByRole('button', { name: 'Docs' }))).toBe('false');
  });

  it('reads the host once for both, however often the panel is opened', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { container } = render(
      <AIGatorSidebarProvider data={data} pins={pins}>
        <Host />
      </AIGatorSidebarProvider>,
    );
    const dock = dockIn(container);
    await user.click(await dock.findByRole('button', { name: 'Jira' }));
    await panelIn(container)!.findByRole('button', { name: /^PROJ-123/ });
    await user.click(dock.getByRole('button', { name: 'Pinned' }));
    await panelIn(container)!.findByText(/Nothing pinned yet/);
    await user.click(dock.getByRole('button', { name: 'Jira' }));
    await panelIn(container)!.findByRole('button', { name: /^PROJ-123/ });

    expect(data.listSources).toHaveBeenCalledTimes(1);
    expect(pins.getPins).toHaveBeenCalledTimes(1);

    // A pin made in the panel shows on the dock's badge at once.
    await user.click(panelIn(container)!.getByRole('button', { name: /^Pin PROJ-123/ }));
    expect(await dock.findByRole('button', { name: 'Pinned, 1 item' })).toBeTruthy();
    await waitFor(() => expect(pins.getPins).toHaveBeenCalledTimes(2));
    expect(data.listSources).toHaveBeenCalledTimes(1);
  });

  it('reads the host twice when the two are not under one provider', async () => {
    const { data, pins } = makeHost();
    const { container } = render(
      <>
        <div data-slot="panel">
          <AIGatorSidebar data={data} pins={pins} />
        </div>
        <div data-slot="dock">
          <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} />
        </div>
      </>,
    );
    await dockIn(container).findByRole('button', { name: 'Jira' });
    await panelIn(container)!.findByRole('button', { name: 'Jira' });
    expect(data.listSources).toHaveBeenCalledTimes(2);
    expect(pins.getPins).toHaveBeenCalledTimes(2);
  });
});
