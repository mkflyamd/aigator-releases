import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AIGatorSidebar } from '../src/index.js';
import { makeHost, renderInShadow } from './helpers.js';

const SRC = join(import.meta.dirname, '..', 'src');

function sources(dir: string): Array<{ file: string; code: string }> {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const file = join(dir, entry.name);
    if (entry.isDirectory()) return sources(file);
    return /\.tsx?$/.test(entry.name) ? [{ file, code: readFileSync(file, 'utf8') }] : [];
  });
}

describe('outside the AI Gator shell', () => {
  afterEach(() => {
    delete (window as { gatorShell?: unknown }).gatorShell;
    vi.unstubAllGlobals();
  });

  it('works with no window.gatorShell, and makes no request of its own', async () => {
    expect('gatorShell' in window).toBe(false);
    const fetchSpy = vi.fn(() => Promise.reject(new Error('The sidebar must not fetch.')));
    vi.stubGlobal('fetch', fetchSpy);
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} inUse={[]} />);

    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    await user.click(await panel.findByRole('button', { name: /^Pin PROJ-123/ }));
    await user.click(await panel.findByRole('button', { name: /^PROJ-123/ }));
    await panel.findByText('Users land on a blank page after signing in.');
    await user.click(panel.getByRole('button', { name: 'Unpin' }));
    await waitFor(() => expect(pins.onUnpin).toHaveBeenCalledTimes(1));

    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('does not touch the shell even when one is present', async () => {
    const touched = vi.fn();
    Object.defineProperty(window, 'gatorShell', {
      configurable: true,
      get() {
        touched();
        return { isShell: true };
      },
    });
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const { panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);

    await user.click(await panel.findByRole('button', { name: 'Jira' }));
    await panel.findByRole('button', { name: /^PROJ-123/ });
    expect(touched).not.toHaveBeenCalled();
  });

  it('has no shell, page-global or backend reference in the component source', () => {
    // Not the adapter (it is the AI Gator host) and not generated data (the built-in logos).
    const component = sources(SRC).filter(
      ({ file }) => !file.includes('adapters') && !file.includes('.generated.'),
    );
    expect(component.length).toBeGreaterThan(4);
    for (const { file, code } of component) {
      for (const banned of [
        'gatorShell',
        'fetch(',
        'XMLHttpRequest',
        '/api/',
        'localStorage',
        'sessionStorage',
        '__CSRF_TOKEN__',
        '_activeTabId',
      ]) {
        expect(code.includes(banned), `${file} mentions ${banned}`).toBe(false);
      }
    }
  });
});

describe('header', () => {
  it('shows the host’s own controls through a slot, in the page’s DOM', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onHostAction = vi.fn();
    const { host, root, panel } = renderInShadow(
      <AIGatorSidebar
        data={data}
        pins={pins}
        headerActions={
          <button type="button" className="host-button" onClick={onHostAction}>
            Pop out
          </button>
        }
      />,
    );
    await panel.findByRole('button', { name: 'Jira' });

    // The control is a child of the outer element, where page styles reach it …
    const control = document.querySelector<HTMLElement>('.host-button');
    expect(control).not.toBeNull();
    expect(root.querySelector('.host-button')).toBeNull();
    // … and the header shows it between the heading and Refresh.
    const slot = root.querySelector('slot');
    expect(slot?.assignedElements()).toEqual([control!.parentElement]);
    expect(control!.parentElement!.parentElement).toBe(host);
    const header = [...root.querySelector('.header')!.children].map(
      (el) => el.getAttribute('aria-label') ?? el.tagName,
    );
    expect(header).toEqual(['H2', 'SLOT', 'Refresh']);

    await user.click(control!);
    expect(onHostAction).toHaveBeenCalledTimes(1);
  });

  it('has a Close button only when the host handles onClose', async () => {
    const user = userEvent.setup();
    const { data, pins } = makeHost();
    const onClose = vi.fn();
    const closable = renderInShadow(<AIGatorSidebar data={data} pins={pins} onClose={onClose} />);
    await closable.panel.findByRole('button', { name: 'Jira' });
    await user.click(closable.panel.getByRole('button', { name: 'Close' }));
    expect(onClose).toHaveBeenCalledTimes(1);

    const plain = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await plain.panel.findByRole('button', { name: 'Jira' });
    expect(plain.panel.queryByRole('button', { name: 'Close' })).toBeNull();
    expect(plain.root.querySelector('slot')).toBeNull();
    expect(plain.host.children).toHaveLength(0);
  });
});

describe('styles', () => {
  it('lives in a shadow root and adds nothing to the page', async () => {
    const { data, pins } = makeHost();
    const { host, root, panel } = renderInShadow(
      <AIGatorSidebar data={data} pins={pins} className="host-slot" />,
    );
    await panel.findByRole('button', { name: 'Jira' });

    expect(document.head.querySelectorAll('style, link[rel="stylesheet"]')).toHaveLength(0);
    expect(document.querySelectorAll('style')).toHaveLength(0);
    expect(document.adoptedStyleSheets).toHaveLength(0);
    // The host's class sizes the outer element; the content is not reachable by page selectors.
    expect(host.className).toBe('host-slot');
    expect(document.querySelector('.panel')).toBeNull();
    expect(root.querySelector('.panel')).not.toBeNull();

    // One constructable stylesheet, shared by every sidebar on the page.
    expect(root.querySelector('style')).toBeNull();
    expect(root.adoptedStyleSheets).toHaveLength(1);
    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText).join('\n');
    expect(rules).toContain(':host');
    expect(rules).toContain('--aigator-sidebar-bg');
    const other = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await other.panel.findByRole('button', { name: 'Jira' });
    expect(other.root.adoptedStyleSheets[0]).toBe(root.adoptedStyleSheets[0]);
  });

  it('paints the switch from its own variables, not from the background or the border', async () => {
    const { data, pins } = makeHost();
    const { root, panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await panel.findByRole('button', { name: 'Jira' });
    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText);
    const switchRules = rules.filter((rule) => rule.includes('.switch-track'));

    expect(switchRules.length).toBeGreaterThanOrEqual(3);
    for (const rule of switchRules) {
      expect(rule).not.toMatch(/var\(--(bg|border)\)/);
    }
    expect(switchRules.join('\n')).toMatch(/var\(--switch-track\)/);
    expect(switchRules.join('\n')).toMatch(/var\(--switch-knob\)/);
    expect(switchRules.join('\n')).toMatch(/var\(--switch-track-on\)/);
    // Each has a fallback that does not depend on the general theme variables.
    const all = rules.join('\n');
    expect(all).toMatch(/--switch-track:\s*var\(--aigator-sidebar-switch-track,\s*#[0-9a-f]{6}\)/);
    expect(all).toMatch(/--switch-knob:\s*var\(--aigator-sidebar-switch-knob,\s*#[0-9a-f]{6}\)/);
    expect(all).toMatch(
      /--switch-track-on:\s*var\(--aigator-sidebar-switch-track-on,\s*var\(--accent\)\)/,
    );
  });

  it('draws dividers from their own variable, which falls back to the border colour', async () => {
    const { data, pins } = makeHost();
    const { root, panel } = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await panel.findByRole('button', { name: 'Jira' });
    const rules = [...root.adoptedStyleSheets[0]!.cssRules].map((rule) => rule.cssText);
    const ruleFor = (selector: string) => rules.find((rule) => rule.startsWith(`${selector} {`))!;

    expect(rules.join('\n')).toMatch(
      /--divider:\s*var\(--aigator-sidebar-divider,\s*var\(--border\)\)/,
    );
    // Lines between parts of the panel …
    expect(ruleFor('.header')).toContain('var(--divider)');
    expect(ruleFor('.body-text')).toContain('var(--divider)');
    // … but not the edge of a control.
    expect(ruleFor('.btn')).toContain('var(--border)');
    expect(ruleFor('.search')).toContain('var(--border)');
  });

  it('puts the theme on the host element, where the stylesheet reads it', async () => {
    const { data, pins } = makeHost();
    const auto = renderInShadow(<AIGatorSidebar data={data} pins={pins} />);
    await auto.panel.findByRole('button', { name: 'Jira' });
    expect(auto.host.dataset.theme).toBe('auto');
    const dark = renderInShadow(<AIGatorSidebar data={data} pins={pins} theme="dark" />);
    await dark.panel.findByRole('button', { name: 'Jira' });
    expect(dark.host.dataset.theme).toBe('dark');
  });

  it('falls back to a <style> element, with the nonce, without constructable stylesheets', async () => {
    const proto = CSSStyleSheet.prototype as { replaceSync?: unknown };
    const replaceSync = Object.getOwnPropertyDescriptor(proto, 'replaceSync')!;
    delete proto.replaceSync;
    try {
      const { data, pins } = makeHost();
      const { root, panel } = renderInShadow(
        <AIGatorSidebar data={data} pins={pins} styleNonce="page-nonce" />,
      );
      await panel.findByRole('button', { name: 'Jira' });

      expect(root.adoptedStyleSheets).toHaveLength(0);
      const style = root.querySelector('style');
      expect(style?.textContent).toContain('--aigator-sidebar-bg');
      expect(style?.nonce).toBe('page-nonce');
      expect(document.querySelectorAll('style')).toHaveLength(0);
    } finally {
      Object.defineProperty(proto, 'replaceSync', replaceSync);
    }
  });
});
