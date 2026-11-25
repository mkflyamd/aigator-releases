import { render, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AIGatorSidebar, AIGatorSidebarProvider } from '../src/index.js';
import { makeHost } from './helpers.js';

/** Queries bound to the content of the sidebar inside the element with this test id. */
function panelIn(container: HTMLElement, slot: string) {
  const host = container.querySelector(`[data-slot="${slot}"]`)!.firstElementChild as HTMLElement;
  return within(host.shadowRoot!.querySelector<HTMLElement>('.panel')!);
}

describe('AIGatorSidebarProvider', () => {
  it('reads the host once for every component below it, and shares pin changes', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { container } = render(
      <AIGatorSidebarProvider data={data} pins={pins}>
        <div data-slot="first">
          <AIGatorSidebar />
        </div>
        <section>
          <div data-slot="second">
            <AIGatorSidebar />
          </div>
        </section>
      </AIGatorSidebarProvider>,
    );
    const first = panelIn(container, 'first');
    const second = panelIn(container, 'second');
    await first.findByRole('button', { name: 'Jira' });
    await second.findByRole('button', { name: 'Jira' });
    expect(data.listSources).toHaveBeenCalledTimes(1);
    expect(pins.getPins).toHaveBeenCalledTimes(1);

    await user.click(first.getByRole('button', { name: 'Jira' }));
    await user.click(await first.findByRole('button', { name: /^Pin PROJ-123/ }));

    // The other sidebar shows the pin without asking the host itself.
    expect((await second.findByRole('list', { name: 'Pinned' })).textContent).toContain('PROJ-123');
    await waitFor(() => expect(pins.getPins).toHaveBeenCalledTimes(2));
    expect(data.listSources).toHaveBeenCalledTimes(1);
  });

  it('says what is missing when a component has neither props nor a provider', () => {
    const quiet = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(() => render(<AIGatorSidebar />)).toThrow(
      '<AIGatorSidebar> needs `data` and `pins`, or an <AIGatorSidebarProvider> above it.',
    );
    quiet.mockRestore();
  });
});
