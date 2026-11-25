// @vitest-environment node
//
// The adapter against a running AI Gator backend. Skipped unless AIGATOR_URL is set:
//
//   AIGATOR_URL=http://127.0.0.1:8003 npm test
//
// It needs no sign-in. It pins and unpins one item in a chat tab of its own and removes that tab's
// pins when it is done.
import { createAIGatorHost } from '../src/adapters/aigator.js';

const base = process.env.AIGATOR_URL?.replace(/\/+$/, '');
const contextId = `sidebar-live-test-${Date.now()}`;

/** What AI Gator's page does for its own calls: add the CSRF header to requests that change data. */
const pageFetch: typeof fetch = async (input, init = {}) => {
  if ((init.method ?? 'GET') === 'GET') return fetch(input, init);
  const { csrf_token } = (await (await fetch(`${base}/api/csrf`)).json()) as { csrf_token: string };
  return fetch(input, { ...init, headers: { ...init.headers, 'X-CSRF-Token': csrf_token } });
};

describe.skipIf(!base)('createAIGatorHost against a running backend', () => {
  const host = createAIGatorHost({ fetch: pageFetch, baseUrl: base ?? '', contextId });

  afterAll(async () => {
    await pageFetch(`${base}/api/context/pins?context_id=${contextId}`, { method: 'DELETE' });
  });

  it('lists the five apps with a connected flag each', async () => {
    const sources = await host.data.listSources();
    expect(sources.map((source) => source.id)).toEqual([
      'jira',
      'confluence',
      'email',
      'onedrive',
      'teams',
    ]);
    for (const source of sources) expect(typeof source.connected).toBe('boolean');
  });

  it('pins, lists and unpins through the real pin store', async () => {
    const item = {
      source: 'jira',
      id: 'PROJ-123',
      label: 'PROJ-123: Fix login redirect',
      url: 'https://jira.example.com/browse/PROJ-123',
      meta: { url: 'https://jira.example.com/browse/PROJ-123', priority: 'High' },
    };
    expect(await host.pins.getPins()).toEqual([]);

    await host.pins.onPin(item);
    expect(await host.pins.getPins()).toEqual([item]);

    await host.pins.onUnpin(item);
    expect(await host.pins.getPins()).toEqual([]);
  });

  it('surfaces the backend’s refusal when a change arrives without the CSRF header', async () => {
    const bare = createAIGatorHost({ fetch, baseUrl: base ?? '', contextId });
    await expect(bare.pins.onUnpin({ source: 'jira', id: 'PROJ-123', label: 'x' })).rejects.toThrow(
      'CSRF token missing or invalid',
    );
  });
});
