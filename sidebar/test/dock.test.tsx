import { act, fireEvent, render, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState, type ReactElement } from 'react';
import {
  AIGatorDock,
  AIGatorSidebar,
  AIGatorSidebarProvider,
  type DockHandle,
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

describe('a dock with more apps than fit', () => {
  const MANY = Array.from({ length: 14 }, (_, index) => ({
    id: `app-${index + 1}`,
    label: `App ${index + 1}`,
    connected: true,
  }));
  async function renderMany(props: { active?: SidebarView | null; side?: 'left' | 'right' } = {}) {
    const { data, pins } = makeHost([ISSUES[0]!]);
    data.listSources.mockResolvedValue(MANY);
    const ui = (active: SidebarView | null) => (
      <AIGatorDock data={data} pins={pins} side={props.side} active={active} onSelect={vi.fn()} />
    );
    const view = renderDock(ui(props.active ?? null));
    await view.dock.findByRole('button', { name: 'App 14' });
    const apps = view.root.querySelector<HTMLElement>('.apps')!;
    const entry = (name: string) => view.dock.getByRole('button', { name });
    const tip = () => view.root.querySelector<HTMLElement>('.tip');
    return { ...view, apps, entry, tip, ui };
  }
  /** Give the scrolling box a size, as a layout engine would. */
  function sized(apps: HTMLElement, clientHeight: number, scrollHeight: number) {
    Object.defineProperty(apps, 'clientHeight', { configurable: true, value: clientHeight });
    Object.defineProperty(apps, 'scrollHeight', { configurable: true, value: scrollHeight });
  }
  /** Say where an element is on screen, as a layout engine would. Returns a way to move it. */
  function placed(el: Element, top: number, height: number, left = 900, width = 54) {
    const at = (y: number) => new DOMRect(left, y, width, height);
    const spy = vi.spyOn(el, 'getBoundingClientRect').mockReturnValue(at(top));
    return (y: number) => spy.mockReturnValue(at(y));
  }
  /** A dock 300 high at the right of the page; the apps scroll in its lower 250. */
  function laidOut(view: Awaited<ReturnType<typeof renderMany>>) {
    placed(view.root.querySelector('.frame')!, 100, 300);
    placed(view.toolbar, 100, 300);
    placed(view.apps, 150, 250);
  }
  const scroll = (apps: HTMLElement) => fireEvent.scroll(apps);

  it('scrolls the apps inside the capsule and keeps the pinned entry out of the scrolling part', async () => {
    const { root, apps, toolbar, entry } = await renderMany();

    expect(apps.querySelectorAll('.entry')).toHaveLength(14);
    const pinnedEntry = entry('Pinned, 1 item');
    expect(apps.contains(pinnedEntry)).toBe(false);
    expect(pinnedEntry.parentElement).toBe(toolbar);
    expect(pinnedEntry.querySelector('.badge')?.textContent).toBe('1');
    // The entries are the tab stops; the box that scrolls is not one.
    expect(apps.tabIndex).toBe(-1);

    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText);
    const ruleFor = (selector: string) => rules.find((rule) => rule.startsWith(`${selector} {`))!;
    // The outer element may not outgrow its container; the list takes what is left and scrolls.
    expect(ruleFor(':host')).toContain('max-height: 100%');
    expect(ruleFor(':host')).toContain('display: inline-flex');
    // (Written as two properties; the CSSOM may hand them back as the `overflow` shorthand.)
    expect(ruleFor('.apps')).toMatch(/overflow-y: auto|overflow: hidden auto/);
    expect(ruleFor('.apps')).toContain('min-height: 0');
    // Entries keep their size instead of being squeezed.
    expect(ruleFor('.entry')).toMatch(/flex: (none|0 0 auto)/);
  });

  it('shows with faded edges which way there are more apps', async () => {
    const { apps } = await renderMany();
    const scrollTo = (top: number) => {
      apps.scrollTop = top;
      scroll(apps);
    };
    sized(apps, 200, 600);

    scrollTo(0);
    expect(apps.className).toBe('apps more-down');
    scrollTo(150);
    expect(apps.className).toBe('apps more-up more-down');
    scrollTo(400);
    expect(apps.className).toBe('apps more-up');

    sized(apps, 600, 600);
    scrollTo(0);
    expect(apps.className).toBe('apps');
  });

  it('labels the entry under the pointer or with keyboard focus, outside the scrolling part', async () => {
    const user = userEvent.setup();
    const { root, apps, toolbar, entry, tip } = await renderMany();
    expect(tip()).toBeNull();

    await user.hover(entry('App 12'));
    expect(tip()?.textContent).toBe('App 12');
    // Not inside anything that clips, and not read twice by a screen reader.
    expect(apps.contains(tip())).toBe(false);
    expect(toolbar.contains(tip())).toBe(false);
    expect(tip()?.getAttribute('aria-hidden')).toBe('true');
    // Pressing the entry does not take its label away.
    await user.click(entry('App 12'));
    expect(tip()?.textContent).toBe('App 12');
    act(() => (root.activeElement as HTMLElement).blur());

    await user.hover(entry('Pinned, 1 item'));
    expect(tip()?.textContent).toBe('Pinned');
    await user.unhover(entry('Pinned, 1 item'));
    expect(tip()).toBeNull();

    act(() => entry('Pinned, 1 item').focus());
    expect(tip()?.textContent).toBe('Pinned');
    await user.keyboard('{End}');
    expect(root.activeElement?.getAttribute('aria-label')).toBe('App 14');
    expect(tip()?.textContent).toBe('App 14');
    await user.keyboard('{ArrowUp}');
    expect(tip()?.textContent).toBe('App 13');
    // Pointer and keyboard: the label goes with whichever moved last.
    await user.hover(entry('App 2'));
    expect(tip()?.textContent).toBe('App 2');
    await user.keyboard('{ArrowUp}');
    expect(tip()?.textContent).toBe('App 12');
    await user.hover(entry('App 3'));
    expect(tip()?.textContent).toBe('App 3');
    await user.unhover(entry('App 3'));
    expect(tip()?.textContent).toBe('App 12');
    act(() => (root.activeElement as HTMLElement).blur());
    expect(tip()).toBeNull();
  });

  it.each([0.8, 1.2])('places the label beside its entry in a page zoomed to %s', async (zoom) => {
    const user = userEvent.setup();
    const view = await renderMany();
    const { root, entry, tip } = view;
    laidOut(view);
    // In the window's pixels the dock begins 40px into its frame.
    const dock = root.querySelector<HTMLElement>('.dock')!;
    Object.defineProperty(dock, 'currentCSSZoom', { value: zoom });
    placed(dock, 100, 300, 940);
    placed(entry('App 3'), 200, 40);

    await user.hover(entry('App 3'));
    // The browser scales these by the zoom again, which gives 40px and the 8px gap, and 120px.
    expect(parseFloat(tip()!.style.left)).toBeCloseTo(40 / zoom - 8);
    expect(parseFloat(tip()!.style.top)).toBeCloseTo(120 / zoom);
  });

  it('keeps the label level with its entry while the apps scroll, and drops it once the entry is out of view', async () => {
    const user = userEvent.setup();
    const view = await renderMany();
    const { apps, entry, tip } = view;
    laidOut(view);
    const move = placed(entry('App 3'), 200, 40);

    await user.hover(entry('App 3'));
    // Beside the dock (8px off its edge), level with the middle of the entry. Without a top
    // layer the label is placed inside the dock's frame.
    expect(tip()?.className).toBe('tip right');
    expect(tip()?.hasAttribute('popover')).toBe(false);
    expect(tip()?.style.left).toBe('-8px');
    expect(tip()?.style.top).toBe('120px');

    move(160);
    scroll(apps);
    expect(tip()?.style.top).toBe('80px');

    // Scrolled above the visible part of the list: no label floating beside nothing.
    move(100);
    scroll(apps);
    expect(tip()).toBeNull();
    move(380);
    scroll(apps);
    expect(tip()?.textContent).toBe('App 3');
    expect(tip()?.style.top).toBe('300px');
    // And below it.
    move(390);
    scroll(apps);
    expect(tip()).toBeNull();
  });

  it('labels an entry where keyboard focus scrolled it to', async () => {
    const user = userEvent.setup();
    const view = await renderMany();
    const { root, entry, tip } = view;
    laidOut(view);
    // The last app is below the visible part of the list until focus brings it into view.
    const last = entry('App 14');
    const move = placed(last, 700, 40);
    const focus = last.focus.bind(last);
    vi.spyOn(last, 'focus').mockImplementation(() => {
      focus();
      move(342);
    });

    act(() => entry('Pinned, 1 item').focus());
    await user.keyboard('{End}');
    expect(root.activeElement).toBe(last);
    expect(tip()?.textContent).toBe('App 14');
    expect(tip()?.style.top).toBe('262px');
  });

  describe('where the browser has a top layer', () => {
    const showPopover = vi.fn();
    beforeEach(() => {
      (HTMLElement.prototype as { showPopover?: unknown }).showPopover = showPopover;
    });
    afterEach(() => {
      delete (HTMLElement.prototype as { showPopover?: unknown }).showPopover;
      showPopover.mockReset();
    });

    it('draws the label there, placed in the viewport, so that nothing around the dock clips it', async () => {
      const user = userEvent.setup();
      const view = await renderMany();
      const { entry, tip } = view;
      laidOut(view);
      placed(entry('App 3'), 200, 40);

      await user.hover(entry('App 3'));
      expect(tip()?.getAttribute('popover')).toBe('manual');
      expect(showPopover).toHaveBeenCalledTimes(1);
      expect(showPopover.mock.contexts[0]).toBe(tip());
      expect(tip()?.style.left).toBe('892px');
      expect(tip()?.style.top).toBe('220px');

      // The label of the next entry is opened there as well.
      placed(entry('App 4'), 246, 40);
      await user.hover(entry('App 4'));
      expect(tip()?.textContent).toBe('App 4');
      expect(tip()?.style.top).toBe('266px');
      expect(showPopover.mock.contexts.at(-1)).toBe(tip());
    });

    it('puts the label on the other side of a dock at the left edge', async () => {
      const user = userEvent.setup();
      const view = await renderMany({ side: 'left' });
      const { entry, tip } = view;
      laidOut(view);
      placed(entry('App 3'), 200, 40);

      await user.hover(entry('App 3'));
      expect(tip()?.className).toBe('tip left');
      expect(tip()?.style.left).toBe('962px');
    });

    it('shows no label, and breaks nothing, when the browser refuses to open it', async () => {
      const user = userEvent.setup();
      showPopover.mockImplementation(() => {
        throw new DOMException('Not connected', 'InvalidStateError');
      });
      const { entry, tip } = await renderMany();

      await user.hover(entry('App 3'));
      expect(tip()?.getAttribute('popover')).toBe('manual');
      await user.click(entry('App 3'));
      expect(entry('App 3')).toBeTruthy();
    });
  });

  it('brings the active entry into view inside the capsule, without scrolling the page', async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      const view = await renderMany();
      const { apps, entry, rerender, ui } = view;
      laidOut(view);
      placed(entry('App 13'), 600, 40);
      placed(entry('App 2'), 120, 40);
      placed(entry('App 5'), 250, 40);

      // Below the visible part: up until it is clear of the faded edge (18px) at the bottom.
      rerender(ui({ source: 'app-13' }));
      expect(apps.scrollTop).toBe(600 + 40 - (150 + 250) + 18);
      // Above it: down until it is clear of the faded edge at the top.
      rerender(ui({ source: 'app-2' }));
      expect(apps.scrollTop).toBe(258 - (150 + 18 - 120));
      // Already in view: nothing moves.
      rerender(ui({ source: 'app-5' }));
      expect(apps.scrollTop).toBe(210);
      expect(scrollIntoView).not.toHaveBeenCalled();
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it('brings the active entry into view when the apps arrive after it was set', async () => {
    const { data, pins } = makeHost();
    let arrive!: (sources: typeof MANY) => void;
    data.listSources.mockReturnValue(new Promise((resolve) => (arrive = resolve)));
    const { root, dock } = renderDock(
      <AIGatorDock data={data} pins={pins} active={{ source: 'app-13' }} onSelect={vi.fn()} />,
    );
    await waitFor(() => expect(root.querySelector('.apps')).not.toBeNull());
    const apps = root.querySelector<HTMLElement>('.apps')!;
    placed(apps, 150, 250);
    // Every entry the list will hold is 600 down the page: stand in for the layout to come.
    vi.spyOn(HTMLButtonElement.prototype, 'getBoundingClientRect').mockReturnValue(
      new DOMRect(900, 600, 40, 40),
    );

    await act(async () => arrive(MANY));
    await dock.findByRole('button', { name: 'App 13' });
    expect(apps.scrollTop).toBe(258);
  });
});

describe('the label of a dock entry', () => {
  it('follows what the entry says while it is showing', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    let signedIn!: () => void;
    const onConnect = vi.fn(() => new Promise<void>((resolve) => (signedIn = resolve)));
    const { dock, root } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} onConnect={onConnect} />,
    );
    const tip = () => root.querySelector<HTMLElement>('.tip');
    const mail = await dock.findByRole('button', { name: 'Mail, not connected' });

    await user.hover(mail);
    expect(tip()?.textContent).toBe('Connect Mail');
    await user.click(mail);
    expect(tip()?.textContent).toBe('Mail: connecting…');

    data.listSources.mockResolvedValueOnce([{ id: 'mail', label: 'Mail', connected: true }]);
    await act(async () => signedIn());
    await dock.findByRole('button', { name: 'Mail' });
    expect(tip()?.textContent).toBe('Mail');
  });

  it('goes when its entry does', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const ref = { current: null as DockHandle | null };
    const { dock, root } = renderDock(
      <AIGatorDock ref={ref} data={data} pins={pins} onSelect={vi.fn()} />,
    );
    await user.hover(await dock.findByRole('button', { name: 'Docs' }));
    expect(root.querySelector('.tip')?.textContent).toBe('Docs');

    data.listSources.mockResolvedValueOnce([{ id: 'jira', label: 'Jira', connected: true }]);
    await act(async () => ref.current!.refresh());
    await waitFor(() => expect(dock.queryByRole('button', { name: 'Docs' })).toBeNull());
    expect(root.querySelector('.tip')).toBeNull();
  });
});

describe('the footer of a dock', () => {
  /** What the capsule holds, top to bottom. */
  const parts = (toolbar: HTMLElement) => [...toolbar.children].map((el) => el.className);
  const mark = (onClick?: () => void) => (
    <button type="button" className="host-mark" aria-label="About" onClick={onClick}>
      i
    </button>
  );

  it('leaves the dock as it was when the host passes none', async () => {
    const { data, pins } = makeHost();
    const plain = renderDock(<AIGatorDock data={data} pins={pins} onSelect={vi.fn()} />);
    await plain.dock.findByRole('button', { name: 'Jira' });

    expect(parts(plain.toolbar)).toEqual(['entry', 'rule', 'apps']);
    expect(plain.root.querySelector('slot')).toBeNull();
    expect(plain.root.querySelector('.footer')).toBeNull();
    expect(plain.host.children).toHaveLength(0);

    // Nothing to show is no footer either: no divider, no empty box at the foot.
    for (const nothing of [null, undefined, false]) {
      const empty = renderDock(
        <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} footer={nothing} />,
      );
      await empty.dock.findByRole('button', { name: 'Jira' });
      expect(empty.toolbar.innerHTML).toBe(plain.toolbar.innerHTML);
      expect(empty.host.children).toHaveLength(0);
    }
  });

  it('shows the host’s content last in the capsule, under the apps and outside the part that scrolls', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onHostAction = vi.fn();
    const { host, root, dock, toolbar } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} footer={mark(onHostAction)} />,
    );
    await dock.findByRole('button', { name: 'Jira' });

    // The content is a child of the outer element, in the page's DOM, where page styles reach it …
    const control = document.querySelector<HTMLElement>('.host-mark');
    expect(control).not.toBeNull();
    expect(root.querySelector('.host-mark')).toBeNull();
    expect(control!.parentElement!.parentElement).toBe(host);
    // … and the capsule shows it after the apps and a divider like the one under the pinned entry.
    expect(parts(toolbar)).toEqual(['entry', 'rule', 'apps', 'rule', 'footer']);
    const slot = root.querySelector('slot')!;
    expect(slot.parentElement).toBe(toolbar.lastElementChild);
    expect(slot.assignedElements()).toEqual([control!.parentElement]);
    // It does not scroll with the apps, and keeps its size when they have to give way.
    expect(root.querySelector('.apps')!.contains(slot)).toBe(false);
    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText);
    expect(rules.find((rule) => rule.startsWith('.footer {'))).toMatch(/flex: (none|0 0 auto)/);

    // The host's own handler hears the press; it is not an entry of the dock.
    await user.click(control!);
    expect(onHostAction).toHaveBeenCalledTimes(1);
    expect(dock.getAllByRole('button').map((entry) => entry.getAttribute('aria-label'))).toEqual([
      'Pinned',
      'Jira',
      'Docs',
      'Mail, not connected',
    ]);
  });

  it('comes and goes with the prop', async () => {
    const { data, pins } = makeHost();
    const ui = (footer: ReactElement | null) => (
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} footer={footer} />
    );
    const { host, dock, toolbar, rerender } = renderDock(ui(null));
    await dock.findByRole('button', { name: 'Jira' });
    const before = toolbar.innerHTML;

    rerender(ui(mark()));
    expect(parts(toolbar)).toEqual(['entry', 'rule', 'apps', 'rule', 'footer']);
    expect(host.querySelector('.host-mark')).not.toBeNull();

    rerender(ui(null));
    expect(toolbar.innerHTML).toBe(before);
    expect(host.children).toHaveLength(0);
  });

  it('leaves the arrow keys to the entries, and the footer a tab stop of its own', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { root, dock } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} footer={mark()} />,
    );
    await dock.findByRole('button', { name: 'Jira' });
    const control = document.querySelector<HTMLElement>('.host-mark')!;
    const focused = () => root.activeElement?.getAttribute('aria-label');
    const tabStops = () =>
      dock
        .getAllByRole('button')
        .filter((entry) => entry.tabIndex === 0)
        .map((entry) => entry.getAttribute('aria-label'));

    // End is the last app and the keys wrap from it to the pinned entry: the footer is not on
    // the way.
    act(() => dock.getByRole('button', { name: 'Pinned' }).focus());
    await user.keyboard('{End}');
    expect(focused()).toBe('Mail, not connected');
    await user.keyboard('{ArrowDown}');
    expect(focused()).toBe('Pinned');
    await user.keyboard('{ArrowDown}');
    expect(focused()).toBe('Jira');

    // The dock does not manage the footer's tab order: it is reached with Tab, after the dock.
    expect(control.hasAttribute('tabindex')).toBe(false);
    expect(control.tabIndex).toBe(0);
    // In the footer the dock's keys do nothing, and the dock's own tab stop stays where it was.
    act(() => control.focus());
    expect(document.activeElement).toBe(control);
    await user.keyboard('{ArrowUp}{Home}{End}{ArrowDown}');
    expect(document.activeElement).toBe(control);
    expect(root.activeElement).toBeNull();
    expect(tabStops()).toEqual(['Jira']);
  });

  it('has no name label, and takes the label of the entry the pointer or the focus left', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { root, dock } = renderDock(
      <AIGatorDock data={data} pins={pins} onSelect={vi.fn()} footer={mark()} />,
    );
    const jira = await dock.findByRole('button', { name: 'Jira' });
    const control = document.querySelector<HTMLElement>('.host-mark')!;
    const tip = () => root.querySelector<HTMLElement>('.tip');

    await user.hover(jira);
    expect(tip()?.textContent).toBe('Jira');
    await user.hover(control);
    expect(tip()).toBeNull();

    act(() => jira.focus());
    expect(tip()?.textContent).toBe('Jira');
    act(() => control.focus());
    expect(tip()).toBeNull();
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
