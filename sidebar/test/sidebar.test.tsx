import { act, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createRef, useState } from 'react';
import {
  AIGatorSidebar,
  itemKey,
  type SidebarData,
  type SidebarHandle,
  type SidebarItem,
  type SidebarView,
} from '../src/index.js';
import { ISSUES, makeHost, renderInShadow } from './helpers.js';

const PINNED = ISSUES[0]!;
const KEY = itemKey(PINNED);

/** Set the search text. (Keystrokes from user-event do not reach React inside a shadow root.) */
function typeInto(box: HTMLElement, value: string) {
  fireEvent.change(box, { target: { value } });
}

describe('sources', () => {
  it('lists the apps the host reports and marks the ones that are not connected', async () => {
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);

    expect(await panel.findByRole('button', { name: 'Jira' })).toBeTruthy();
    expect(panel.getByRole('button', { name: 'Docs' })).toBeTruthy();
    // A source that is not connected is shown, but cannot be opened.
    expect(panel.getByText('Mail')).toBeTruthy();
    expect(panel.getByText('Not connected')).toBeTruthy();
    expect(panel.queryByRole('button', { name: 'Mail' })).toBeNull();
    expect(panel.queryByRole('button', { name: 'Connect Mail' })).toBeNull();
    expect(data.listSources).toHaveBeenCalledTimes(1);
  });

  it('hands sign-in to the host through onConnect', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onConnect = vi.fn();
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} onConnect={onConnect} />,
    );

    await user.click(await panel.findByRole('button', { name: 'Connect Mail' }));
    expect(onConnect).toHaveBeenCalledWith({ id: 'mail', label: 'Mail', connected: false });
    // Nothing was returned, so the host says when to ask again (ref.refresh()).
    expect(data.listSources).toHaveBeenCalledTimes(1);
  });

  it('asks for the apps again when the promise onConnect returned settles', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    let signedIn!: () => void;
    const onConnect = vi.fn(() => new Promise<void>((resolve) => (signedIn = resolve)));
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} onConnect={onConnect} />,
    );
    await user.click(await panel.findByRole('button', { name: 'Connect Mail' }));

    // While the sign-in runs the button cannot start a second one, and nothing is re-read yet.
    const pending = panel.getByRole('button', { name: 'Connect Mail' }) as HTMLButtonElement;
    expect(pending.disabled).toBe(true);
    expect(pending.textContent).toBe('Connecting…');
    expect(data.listSources).toHaveBeenCalledTimes(1);

    data.listSources.mockResolvedValueOnce([{ id: 'mail', label: 'Mail', connected: true }]);
    await act(async () => signedIn());

    expect(await panel.findByRole('button', { name: 'Mail' })).toBeTruthy();
    expect(data.listSources).toHaveBeenCalledTimes(2);
  });

  it('sees the new state of a host that keeps "connected" in React state', async () => {
    const user = userEvent.setup();
    const { pins } = makeHost();
    function Host() {
      const [connected, setConnected] = useState(false);
      // A new object on every render, closing over the state of that render.
      const data: SidebarData = {
        listSources: async () => [{ id: 'mail', label: 'Mail', connected }],
        search: async () => [],
        getItem: async (source, id) => ({ source, id, label: id }),
      };
      const onConnect = async () => {
        await new Promise((resolve) => setTimeout(resolve, 5));
        setConnected(true);
      };
      return <AIGatorSidebar data={data} pins={pins} onConnect={onConnect} />;
    }
    const { panel } = renderInShadow(<Host />);
    await user.click(await panel.findByRole('button', { name: 'Connect Mail' }));

    expect(await panel.findByRole('button', { name: 'Mail' })).toBeTruthy();
  });

  it('says why a connect failed, and still asks for the apps again', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onConnect = vi.fn(() => Promise.reject(new Error('Sign-in was cancelled')));
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} onConnect={onConnect} />,
    );
    await user.click(await panel.findByRole('button', { name: 'Connect Mail' }));

    expect((await panel.findByRole('alert')).textContent).toBe(
      'Could not connect Mail. Sign-in was cancelled',
    );
    await waitFor(() => expect(data.listSources).toHaveBeenCalledTimes(2));
    const again = panel.getByRole('button', { name: 'Connect Mail' }) as HTMLButtonElement;
    expect(again.disabled).toBe(false);
  });

  it('shows the host error and retries', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    data.listSources.mockRejectedValueOnce(new Error('Backend is down'));
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);

    expect(await panel.findByText(/Could not load apps\. Backend is down/)).toBeTruthy();
    await user.click(panel.getByRole('button', { name: 'Try again' }));
    expect(await panel.findByRole('button', { name: 'Jira' })).toBeTruthy();
  });

  it('does not ask again when the host passes new objects on every render', async () => {
    const { data, pins } = makeHost();
    const { panel, rerender } = renderInShadow(
      <AIGatorSidebar data={{ ...data }} pins={{ ...pins }} />,
    );
    await panel.findByRole('button', { name: 'Jira' });

    rerender(<AIGatorSidebar data={{ ...data }} pins={{ ...pins }} />);
    rerender(<AIGatorSidebar data={{ ...data }} pins={{ ...pins }} />);
    expect(data.listSources).toHaveBeenCalledTimes(1);
    expect(pins.getPins).toHaveBeenCalledTimes(1);
  });
});

describe('a view chosen by the host', () => {
  it('opens straight to an app, with no way back to a home the host does not show', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} view={{ source: 'jira' }} />,
    );

    expect(await panel.findByRole('button', { name: /^PROJ-123/ })).toBeTruthy();
    expect(panel.getByRole('heading', { level: 2 }).textContent).toBe('Jira');
    expect(panel.queryByRole('button', { name: 'Back' })).toBeNull();

    // Opening an item and coming back from it stays inside the sidebar.
    await user.click(panel.getByRole('button', { name: /^PROJ-123/ }));
    await panel.findByText('Users land on a blank page after signing in.');
    await user.click(panel.getByRole('button', { name: 'Back' }));
    expect(await panel.findByRole('searchbox', { name: 'Search Jira' })).toBeTruthy();
    expect(panel.queryByRole('button', { name: 'Back' })).toBeNull();
  });

  it('follows the host from one app to another and starts each one clean', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const ui = (source: string) => <AIGatorSidebar data={data} pins={pins} view={{ source }} />;
    const { panel, rerender } = renderInShadow(ui('jira'));
    typeInto(await panel.findByRole('searchbox'), 'login');
    await user.click(await panel.findByRole('button', { name: /^PROJ-123/ }));
    await panel.findByText('Users land on a blank page after signing in.');

    rerender(ui('docs'));
    expect(await panel.findByRole('button', { name: 'Release checklist' })).toBeTruthy();
    expect((panel.getByRole('searchbox', { name: 'Search Docs' }) as HTMLInputElement).value).toBe(
      '',
    );
    expect(data.search).toHaveBeenLastCalledWith('docs', '', expect.anything());
  });

  it('reports the app the person chose and Back, and moves only when the host says so', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onViewChange = vi.fn();
    const ui = (view: SidebarView) => (
      <AIGatorSidebar data={data} pins={pins} view={view} onViewChange={onViewChange} />
    );
    const { panel, rerender } = renderInShadow(ui('home'));

    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    expect(onViewChange).toHaveBeenLastCalledWith({ source: 'jira' });
    // The host has not passed the new view yet: still home.
    expect(panel.getByRole('button', { name: 'Jira' })).toBeTruthy();

    rerender(ui({ source: 'jira' }));
    await panel.findByRole('button', { name: /^PROJ-123/ });
    await user.click(panel.getByRole('button', { name: 'Back' }));
    expect(onViewChange).toHaveBeenLastCalledWith('home');
  });

  it('shows the pinned list on its own for the pins view', async () => {
    const { data, pins } = makeHost([PINNED]);
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} view="pins" />);

    expect((await panel.findByRole('list', { name: 'Pinned' })).textContent).toContain('PROJ-123');
    expect(panel.getByRole('heading', { level: 2 }).textContent).toBe('Pinned');
    expect(panel.queryByRole('list', { name: 'Apps' })).toBeNull();
    expect(panel.queryByRole('heading', { name: 'Apps' })).toBeNull();
  });

  it('tells the host about the chosen app without a view prop too', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onViewChange = vi.fn();
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} onViewChange={onViewChange} />,
    );

    await user.click(await panel.findByRole('button', { name: 'Docs' }));
    expect(await panel.findByRole('button', { name: 'Release checklist' })).toBeTruthy();
    expect(onViewChange).toHaveBeenLastCalledWith({ source: 'docs' });
  });
});

describe('browse and search', () => {
  it('browses a source with an empty query and groups what comes back', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);

    await user.click(await panel.findByRole('button', { name: 'Jira' }));

    expect(
      await panel.findByRole('button', { name: /^PROJ-123: Fix login redirect/ }),
    ).toBeTruthy();
    expect(panel.getByRole('button', { name: /^PROJ-124/ })).toBeTruthy();
    expect(panel.getByRole('heading', { name: 'Assigned to me' })).toBeTruthy();
    expect(panel.getByRole('heading', { name: 'Watching' })).toBeTruthy();
    expect(data.search).toHaveBeenCalledWith('jira', '', expect.objectContaining({}));
    expect(data.search.mock.calls[0]![2]!.signal).toBeInstanceOf(AbortSignal);
  });

  it('searches as the user types and shows only the answer to the latest query', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    await panel.findByRole('button', { name: /^PROJ-123/ });

    // The answer to the first query arrives after the answer to the second one.
    let releaseSlow!: (items: SidebarItem[]) => void;
    data.search.mockImplementationOnce(
      (_source, _query, options?: { signal?: AbortSignal }) =>
        new Promise<SidebarItem[]>((resolve) => {
          releaseSlow = resolve;
          expect(options?.signal?.aborted).toBe(false);
        }),
    );
    const box = panel.getByRole('searchbox', { name: 'Search Jira' });
    typeInto(box, 'login');
    await waitFor(() =>
      expect(data.search).toHaveBeenLastCalledWith('jira', 'login', expect.anything()),
    );
    const slowSignal = data.search.mock.calls.at(-1)![2]!.signal!;

    typeInto(box, 'onboarding');
    await waitFor(() =>
      expect(data.search).toHaveBeenLastCalledWith('jira', 'onboarding', expect.anything()),
    );
    expect(slowSignal.aborted).toBe(true);
    await act(async () => releaseSlow([ISSUES[0]!]));

    expect(await panel.findByRole('button', { name: /^PROJ-124/ })).toBeTruthy();
    expect(panel.queryByRole('button', { name: /^PROJ-123/ })).toBeNull();
  });

  it('says so when nothing matches', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    typeInto(panel.getByRole('searchbox'), 'zzz');

    expect(await panel.findByText('Nothing in Jira matches “zzz”.')).toBeTruthy();
  });

  it('opens an item through getItem and shows its fields and text', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    await user.click(await panel.findByRole('button', { name: /^PROJ-123/ }));

    expect(await panel.findByText('Users land on a blank page after signing in.')).toBeTruthy();
    expect(panel.getByText('Status')).toBeTruthy();
    expect(data.getItem).toHaveBeenCalledWith('jira', 'PROJ-123', expect.anything());
    const link = panel.getByRole('link', { name: /Open/ });
    expect(link.getAttribute('href')).toBe('https://jira.example.com/browse/PROJ-123');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');

    await user.click(panel.getByRole('button', { name: 'Back' }));
    expect(await panel.findByRole('searchbox', { name: 'Search Jira' })).toBeTruthy();
    // Going back shows the list that was already loaded.
    expect(data.search).toHaveBeenCalledTimes(1);
  });

  it('only offers web links, and lets the host open them its own way', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    data.search.mockResolvedValue([
      { source: 'jira', id: 'A', label: 'Scripted', url: 'javascript:alert(1)' },
      { source: 'jira', id: 'B', label: 'Linked', url: 'https://jira.example.com/browse/B' },
    ]);
    data.getItem.mockImplementation(async (source, id) => ({
      source,
      id,
      label: id === 'A' ? 'Scripted' : 'Linked',
      url: id === 'A' ? 'javascript:alert(1)' : 'https://jira.example.com/browse/B',
    }));
    const onOpenUrl = vi.fn();
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} onOpenUrl={onOpenUrl} />,
    );
    await user.click(await panel.findByRole('button', { name: 'Jira' }));

    await user.click(await panel.findByRole('button', { name: 'Scripted' }));
    await panel.findByRole('heading', { name: 'Scripted' });
    await waitFor(() => expect(data.getItem).toHaveBeenCalledTimes(1));
    expect(panel.queryByRole('link')).toBeNull();

    await user.click(panel.getByRole('button', { name: 'Back' }));
    await user.click(await panel.findByRole('button', { name: 'Linked' }));
    await user.click(await panel.findByRole('link', { name: /Open/ }));
    expect(onOpenUrl).toHaveBeenCalledWith(
      'https://jira.example.com/browse/B',
      expect.objectContaining({ source: 'jira', id: 'B' }),
    );
  });
});

describe('pins', () => {
  it('pins through the host and lists the pin', async () => {
    const user = userEvent.setup();
    const { data, pins, store } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} inUse={[]} />);
    expect(await panel.findByText(/Nothing pinned yet/)).toBeTruthy();

    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    const pin = await panel.findByRole('button', { name: 'Pin PROJ-123: Fix login redirect' });
    expect(pin.hasAttribute('data-pinned')).toBe(false);
    await user.click(pin);

    // The host receives the item exactly as it supplied it.
    await waitFor(() => expect(pins.onPin).toHaveBeenCalledWith(PINNED));
    expect(store.has(KEY)).toBe(true);
    const unpin = await panel.findByRole('button', { name: 'Unpin PROJ-123: Fix login redirect' });
    expect(unpin.hasAttribute('data-pinned')).toBe(true);
    // The host is asked again after the change: it is the record of what is pinned.
    await waitFor(() => expect(pins.getPins).toHaveBeenCalledTimes(2));

    await user.click(panel.getByRole('button', { name: 'Back' }));
    const list = await panel.findByRole('list', { name: 'Pinned' });
    expect(list.textContent).toContain('PROJ-123: Fix login redirect');
  });

  it('works with a host that keeps its pins in React state', async () => {
    const user = userEvent.setup();
    const { data } = makeHost();
    function Host() {
      const [stored, setStored] = useState<SidebarItem[]>([]);
      // New callbacks on every render, each closing over the list of that render. The state
      // changes after a round trip, as it would with a host backend.
      const saved = () => new Promise((resolve) => setTimeout(resolve, 5));
      const pins = {
        getPins: async () => stored,
        onPin: async (item: SidebarItem) => {
          await saved();
          setStored((prev) => [...prev, item]);
        },
        onUnpin: async (item: SidebarItem) => {
          await saved();
          setStored((prev) => prev.filter((pin) => itemKey(pin) !== itemKey(item)));
        },
      };
      return <AIGatorSidebar data={data} pins={pins} />;
    }
    const { panel } = renderInShadow(<Host />);
    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    await user.click(await panel.findByRole('button', { name: /^Pin PROJ-123/ }));
    await user.click(panel.getByRole('button', { name: 'Back' }));

    const list = await panel.findByRole('list', { name: 'Pinned' });
    // Still there once the sidebar has asked the host again.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(list.textContent).toContain('PROJ-123');

    await user.click(panel.getByRole('button', { name: /^Unpin PROJ-123/ }));
    expect(await panel.findByText(/Nothing pinned yet/)).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(panel.queryByRole('list', { name: 'Pinned' })).toBeNull();
  });

  it('drops the pins of one chat and reads the next chat’s when contextKey changes', async () => {
    const user = userEvent.setup();
    const { data } = makeHost();
    const other = ISSUES[1]!;
    const stores: Record<string, SidebarItem[]> = { 'chat-1': [PINNED], 'chat-2': [other] };
    let chat = 'chat-1';
    const pins = {
      getPins: vi.fn(async () => stores[chat]!),
      onPin: vi.fn(),
      onUnpin: vi.fn(async (item: SidebarItem) => {
        stores[chat] = stores[chat]!.filter((pin) => itemKey(pin) !== itemKey(item));
      }),
    };
    const ui = () => <AIGatorSidebar data={data} pins={pins} contextKey={chat} />;
    const { panel, rerender } = renderInShadow(ui());
    await panel.findByRole('button', { name: /^Unpin PROJ-123/ });

    chat = 'chat-2';
    rerender(ui());
    // Gone at once, not after the answer: nothing of chat 1 is left to click.
    expect(panel.queryByRole('button', { name: /^Unpin PROJ-123/ })).toBeNull();
    await user.click(await panel.findByRole('button', { name: /^Unpin PROJ-124/ }));

    await waitFor(() => expect(pins.onUnpin).toHaveBeenCalledWith(other));
    expect(stores).toEqual({ 'chat-1': [PINNED], 'chat-2': [] });
    expect(pins.getPins).toHaveBeenCalledTimes(3);
  });

  it('shows what the host has, including pins made elsewhere, after refresh()', async () => {
    const { data, pins, store } = makeHost();
    const ref = createRef<SidebarHandle>();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} ref={ref} />);
    await panel.findByText(/Nothing pinned yet/);

    store.set(KEY, PINNED);
    await act(() => ref.current!.refresh());
    expect((await panel.findByRole('list', { name: 'Pinned' })).textContent).toContain('PROJ-123');
  });

  it('keeps a pin that is still being saved when another pin is re-read first', async () => {
    const user = userEvent.setup();
    const { data, pins, store } = makeHost();
    const slow = ISSUES[1]!;
    let finishSlow!: () => void;
    pins.onPin.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishSlow = () => {
            store.set(itemKey(slow), slow);
            resolve();
          };
        }),
    );
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await panel.findByText(/Nothing pinned yet/);
    await user.click(await panel.findByRole('button', { name: 'Jira' }));

    await user.click(await panel.findByRole('button', { name: /^Pin PROJ-124/ }));
    await user.click(panel.getByRole('button', { name: /^Pin PROJ-123/ }));
    // The second pin is saved and re-read; the host's answer does not have the first one yet.
    await waitFor(() => expect(pins.getPins).toHaveBeenCalledTimes(2));
    await act(async () => {
      await pins.getPins.mock.results[1]!.value;
    });
    expect(panel.getByRole('button', { name: /^Unpin PROJ-124/ })).toBeTruthy();

    await act(async () => finishSlow());
    await waitFor(() => expect(pins.getPins).toHaveBeenCalledTimes(3));
    expect(await panel.findByRole('button', { name: /^Unpin PROJ-123/ })).toBeTruthy();
    expect(panel.getByRole('button', { name: /^Unpin PROJ-124/ })).toBeTruthy();
  });

  it('undoes a pin the host rejects and says why', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    pins.onPin.mockRejectedValueOnce(new Error('Pin limit reached'));
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await panel.findByText(/Nothing pinned yet/);
    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    const pin = await panel.findByRole('button', { name: /^Pin PROJ-123/ });
    // The host never answers the re-read, so only the sidebar's own undo can put the row back.
    pins.getPins.mockImplementation(() => new Promise(() => {}));
    await user.click(pin);

    expect((await panel.findByRole('alert')).textContent).toContain('Pin limit reached');
    // Back to "Pin": the row no longer offers "Unpin".
    expect(panel.getByRole('button', { name: /^Pin PROJ-123/ })).toBeTruthy();
    expect(panel.queryByRole('button', { name: /^Unpin PROJ-123/ })).toBeNull();
    expect(pins.getPins).toHaveBeenCalledTimes(2);
  });

  it('unpins through the host', async () => {
    const user = userEvent.setup();
    const { data, pins, store } = makeHost([PINNED]);
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} inUse={[]} />);

    await user.click(await panel.findByRole('button', { name: /^Unpin PROJ-123/ }));

    await waitFor(() => expect(pins.onUnpin).toHaveBeenCalledWith(PINNED));
    expect(store.has(KEY)).toBe(false);
    expect(await panel.findByText(/Nothing pinned yet/)).toBeTruthy();
    expect(pins.onToggleUse).not.toHaveBeenCalled();
  });

  it('keeps the pin when the host rejects the unpin', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost([PINNED]);
    pins.onUnpin.mockRejectedValueOnce(new Error('Read only'));
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    const unpin = await panel.findByRole('button', { name: /^Unpin PROJ-123/ });
    // The host never answers the re-read, so only the sidebar's own undo can put the pin back.
    pins.getPins.mockImplementation(() => new Promise(() => {}));
    await user.click(unpin);

    expect((await panel.findByRole('alert')).textContent).toContain('Read only');
    expect(panel.getByRole('list', { name: 'Pinned' }).textContent).toContain('PROJ-123');
    expect(pins.getPins).toHaveBeenCalledTimes(2);
  });
});

describe('use in this chat', () => {
  it('reports the switch to the host and shows only what the host says is in use', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost([PINNED]);
    const ui = (inUse: string[]) => <AIGatorSidebar data={data} pins={pins} inUse={inUse} />;
    const { panel, rerender } = renderInShadow(ui([]));
    const name = 'Use PROJ-123: Fix login redirect in this chat';
    const toggle = await panel.findByRole('switch', { name });
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    await user.click(toggle);
    expect(pins.onToggleUse).toHaveBeenCalledWith(PINNED, true);
    // The sidebar does not guess: until the host confirms, the switch stays where it was.
    expect(panel.getByRole('switch', { name }).getAttribute('aria-checked')).toBe('false');

    rerender(ui([KEY]));
    expect(panel.getByRole('switch', { name }).getAttribute('aria-checked')).toBe('true');

    await user.click(panel.getByRole('switch', { name }));
    expect(pins.onToggleUse).toHaveBeenLastCalledWith(PINNED, false);

    // The user removed the chip in the host's message box instead: the switch follows.
    rerender(ui([]));
    expect(panel.getByRole('switch', { name }).getAttribute('aria-checked')).toBe('false');
  });

  it('follows setInUse() on the ref for hosts that do not pass the prop', async () => {
    const { data, pins } = makeHost([PINNED]);
    const ref = createRef<SidebarHandle>();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} ref={ref} />);
    const toggle = await panel.findByRole('switch');
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    act(() => ref.current!.setInUse([KEY]));
    expect(panel.getByRole('switch').getAttribute('aria-checked')).toBe('true');
    act(() => ref.current!.setInUse([]));
    expect(panel.getByRole('switch').getAttribute('aria-checked')).toBe('false');
  });

  it('shows the same state on the open item as in the pinned list', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost([PINNED]);
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} inUse={[KEY]} />);

    await user.click(await panel.findByRole('button', { name: /^PROJ-123: Fix login redirect/ }));
    const toggle = await panel.findByRole('switch');
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(toggle.textContent).toContain('Use in this chat');
  });

  it('takes an item out of the chat before unpinning it', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost([PINNED]);
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} inUse={[KEY]} />);

    await user.click(await panel.findByRole('button', { name: /^Unpin PROJ-123/ }));

    await waitFor(() => expect(pins.onUnpin).toHaveBeenCalledWith(PINNED));
    expect(pins.onToggleUse).toHaveBeenCalledWith(PINNED, false);
    expect(pins.onToggleUse.mock.invocationCallOrder[0]!).toBeLessThan(
      pins.onUnpin.mock.invocationCallOrder[0]!,
    );
  });

  it('has no switch when the host does not handle onToggleUse', async () => {
    const { data, pins } = makeHost([PINNED]);
    const { getPins, onPin, onUnpin } = pins;
    const { panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={{ getPins, onPin, onUnpin }} />,
    );

    await panel.findByRole('list', { name: 'Pinned' });
    expect(panel.queryByRole('switch')).toBeNull();
  });
});
