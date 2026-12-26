import { createAIGatorHost, htmlToText } from '../src/adapters/aigator.js';

type Route = (request: { url: URL; method: string; body: unknown }) => unknown;

/**
 * A stand-in for AI Gator's backend. Routes are keyed `METHOD /path`; a route returns the JSON
 * body, or a `Response` to answer with an error. Every call is recorded.
 */
function backend(routes: Record<string, Route>) {
  const calls: Array<{ method: string; path: string; search: string; body: unknown }> = [];
  // A plain function, like `window.fetch`: it must not be invoked as a method of another object.
  const fetch = vi.fn(async function (this: unknown, input: RequestInfo | URL, init?: RequestInit) {
    expect(this).toBeUndefined();
    const url = new URL(String(input), 'http://127.0.0.1:8003');
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    const path = decodeURIComponent(url.pathname);
    calls.push({ method, path, search: url.search, body });
    const route = routes[`${method} ${path}`];
    if (!route) return Response.json({ detail: 'Not Found' }, { status: 404 });
    const answer = route({ url, method, body });
    return answer instanceof Response ? answer : Response.json(answer);
  });
  return { fetch: fetch as unknown as typeof globalThis.fetch, calls, spy: fetch };
}

const paths = (calls: Array<{ method: string; path: string }>) =>
  calls.map((call) => `${call.method} ${call.path}`);

describe('createAIGatorHost', () => {
  it('asks for nothing until the sidebar does', () => {
    const { fetch, spy } = backend({});
    createAIGatorHost({ fetch });
    expect(spy).not.toHaveBeenCalled();
  });

  it('lists the apps with what AI Gator says is connected', async () => {
    const { fetch, calls } = backend({
      'GET /api/auth/status': () => ({ authenticated: true, teams_token_ok: false }),
      'GET /api/config/jira/status': () => ({ configured: true, user: 'Sam Example' }),
      'GET /api/config/confluence/status': () => ({ configured: false }),
    });
    const { data } = createAIGatorHost({ fetch });

    expect(await data.listSources()).toEqual([
      { id: 'jira', label: 'Jira', connected: true, icon: '/static/icons/jira.svg' },
      {
        id: 'confluence',
        label: 'Confluence',
        connected: false,
        icon: '/static/icons/confluence.svg',
      },
      { id: 'email', label: 'Outlook', connected: true, icon: '/static/icons/outlook.svg' },
      { id: 'onedrive', label: 'OneDrive', connected: true, icon: '/static/icons/onedrive.svg' },
      { id: 'teams', label: 'Teams', connected: false, icon: '/static/icons/teams.svg' },
    ]);
    // Status reads only: no settings, no CSRF token, no sign-in capture.
    expect(paths(calls).sort()).toEqual([
      'GET /api/auth/status',
      'GET /api/config/confluence/status',
      'GET /api/config/jira/status',
    ]);
  });

  it('only asks about the apps it was told to offer', async () => {
    const { fetch, calls } = backend({
      'GET /api/config/jira/status': () => ({ configured: true }),
    });
    const { data } = createAIGatorHost({
      fetch,
      sources: ['jira'],
      baseUrl: 'http://127.0.0.1:8003/',
    });

    expect(await data.listSources()).toEqual([
      {
        id: 'jira',
        label: 'Jira',
        connected: true,
        icon: 'http://127.0.0.1:8003/static/icons/jira.svg',
      },
    ]);
    expect(paths(calls)).toEqual(['GET /api/config/jira/status']);
  });

  it('treats one failed status check as not connected, and all failed as an error', async () => {
    const some = backend({
      'GET /api/auth/status': () => ({ authenticated: true, teams_token_ok: true }),
    });
    const sources = await createAIGatorHost({ fetch: some.fetch }).data.listSources();
    expect(sources.map((source) => [source.id, source.connected])).toEqual([
      ['jira', false],
      ['confluence', false],
      ['email', true],
      ['onedrive', true],
      ['teams', true],
    ]);

    const none = backend({});
    await expect(createAIGatorHost({ fetch: none.fetch }).data.listSources()).rejects.toThrow(
      'Not Found',
    );
  });

  it('browses Jira as the sections of "my work", once per issue, for the current chat tab', async () => {
    const issue = (key: string, summary: string) => ({
      key,
      summary,
      status: 'In Progress',
      priority: 'High',
      url: `https://jira.example.com/browse/${key}`,
    });
    const { fetch, calls } = backend({
      'GET /api/jira/my-work': () => ({
        assigned: [issue('PROJ-123', 'Fix login redirect')],
        reported: [],
        watched: [issue('PROJ-124', 'Update onboarding copy')],
        recent: [issue('PROJ-123', 'Fix login redirect')],
        filters: [{ id: '1', name: 'Mine', jql: 'assignee = currentUser()' }],
      }),
    });
    const { data } = createAIGatorHost({ fetch, contextId: () => 'tab 2' });

    expect(await data.search('jira', '')).toEqual([
      {
        source: 'jira',
        id: 'PROJ-123',
        label: 'PROJ-123: Fix login redirect',
        url: 'https://jira.example.com/browse/PROJ-123',
        // The same `meta` AI Gator's own pane stores with a Jira pin.
        meta: { url: 'https://jira.example.com/browse/PROJ-123', priority: 'High' },
        subtitle: 'In Progress · High',
        group: 'Assigned to me',
      },
      expect.objectContaining({ id: 'PROJ-124', group: 'Watching' }),
    ]);
    expect(calls[0]!.search).toBe('?context_id=tab%202');
  });

  it('searches Jira by issue key or by text', async () => {
    const { fetch, calls } = backend({
      'GET /api/jira/filter-issues': () => ({ issues: [] }),
    });
    const { data } = createAIGatorHost({ fetch });

    await data.search('jira', 'proj-123');
    await data.search('jira', 'say "hi" \\ now');
    const jql = calls.map((call) => new URLSearchParams(call.search).get('jql'));
    expect(jql).toEqual([
      'key = "PROJ-123"',
      'text ~ "say \\"hi\\" \\\\ now" ORDER BY updated DESC',
    ]);
    expect(new URLSearchParams(calls[0]!.search).get('context_id')).toBe('default');
  });

  it('browses and searches the other apps on their own routes', async () => {
    const { fetch, calls } = backend({
      'GET /api/confluence/recent-pages': () => ({
        pages: [
          {
            id: '42',
            title: 'Release checklist',
            space: 'Docs',
            url: 'https://wiki.example.com/42',
          },
        ],
      }),
      'POST /api/confluence/search': () => ({ pages: [], spaces: [{ key: 'DOCS' }] }),
      'GET /api/email/inbox': () => ({
        messages: [{ id: 'm1', subject: '', from_name: 'Sam Example', received_at: '' }],
      }),
      'GET /api/email/search': () => ({ messages: [] }),
      'GET /api/onedrive/recent': () => ({
        items: [{ id: 'f1', name: 'Plan.docx', web_url: 'https://files.example.com/f1' }],
      }),
      'GET /api/onedrive/search': () => ({ items: [] }),
      'GET /api/teams/chats': () => ({
        chats: [
          {
            id: '19:abc@thread.v2',
            topic: 'Launch',
            chat_type: 'group',
            last_sender: 'Sam',
            last_message: '<p>Ready</p>',
          },
        ],
      }),
      'GET /api/teams/search': () => ({ chats: [] }),
    });
    const { data } = createAIGatorHost({ fetch });

    expect(await data.search('confluence', '')).toEqual([
      {
        source: 'confluence',
        id: '42',
        label: 'Release checklist',
        url: 'https://wiki.example.com/42',
        meta: { url: 'https://wiki.example.com/42', space: 'Docs' },
        subtitle: 'Docs',
      },
    ]);
    expect(await data.search('email', '')).toEqual([
      {
        source: 'email',
        id: 'm1',
        label: '(no subject)',
        meta: { from: 'Sam Example' },
        subtitle: 'Sam Example',
      },
    ]);
    expect(await data.search('onedrive', '')).toEqual([
      {
        source: 'onedrive',
        id: 'f1',
        label: 'Plan.docx',
        url: 'https://files.example.com/f1',
        meta: { file_path: 'Plan.docx', web_url: 'https://files.example.com/f1', drive_id: '' },
      },
    ]);
    expect(await data.search('teams', '')).toEqual([
      {
        source: 'teams',
        id: '19:abc@thread.v2',
        label: 'Launch',
        meta: { type: 'group' },
        subtitle: 'Sam: Ready',
      },
    ]);

    calls.length = 0;
    await data.search('confluence', 'release notes');
    await data.search('email', 'a&b');
    await data.search('onedrive', 'plan');
    await data.search('teams', 'launch');
    expect(calls).toEqual([
      {
        method: 'POST',
        path: '/api/confluence/search',
        search: '',
        body: { query: 'release notes', scope: 'pages' },
      },
      { method: 'GET', path: '/api/email/search', search: '?q=a%26b&top=25', body: undefined },
      { method: 'GET', path: '/api/onedrive/search', search: '?q=plan', body: undefined },
      { method: 'GET', path: '/api/teams/search', search: '?q=launch', body: undefined },
    ]);
    await expect(data.search('calendar', '')).rejects.toThrow('no "calendar" app');
  });

  it('opens an issue, a page and a mail as fields and plain text', async () => {
    const { fetch, calls } = backend({
      'GET /api/jira/issue/PROJ-123': () => ({
        key: 'PROJ-123',
        summary: 'Fix login redirect',
        status: 'In Progress',
        priority: 'High',
        assignee: 'Sam Example',
        reporter: '',
        type: 'Bug',
        description: 'Users land on a blank page.',
        url: 'https://jira.example.com/browse/PROJ-123',
      }),
      'GET /api/confluence/page/42': () => ({
        id: '42',
        title: 'Release checklist',
        space: 'Docs',
        url: 'https://wiki.example.com/42',
        body_view: '<h1>Steps</h1><p>Tag the build.</p><script>alert(1)</script>',
        last_modifier: 'Sam Example',
      }),
      'GET /api/email/messages/m 1': () => ({
        id: 'another-id',
        subject: 'Launch plan',
        from_name: 'Sam Example',
        from_email: 'sam@example.com',
        to: [{ name: 'Alex Example', email: 'alex@example.com' }],
        cc: [],
        body_text: 'See the attached plan.',
        body_html: '<p>See the attached plan.</p>',
      }),
    });
    const { data } = createAIGatorHost({ fetch });

    expect(await data.getItem('jira', 'PROJ-123')).toEqual({
      source: 'jira',
      id: 'PROJ-123',
      label: 'PROJ-123: Fix login redirect',
      url: 'https://jira.example.com/browse/PROJ-123',
      meta: { url: 'https://jira.example.com/browse/PROJ-123', priority: 'High' },
      subtitle: 'In Progress · High',
      fields: [
        { label: 'Type', value: 'Bug' },
        { label: 'Status', value: 'In Progress' },
        { label: 'Priority', value: 'High' },
        { label: 'Assignee', value: 'Sam Example' },
      ],
      body: 'Users land on a blank page.',
    });
    expect(calls[0]!.search).toBe('?context_id=default');

    const page = await data.getItem('confluence', '42');
    expect(page.body).toBe('Steps\nTag the build.');
    expect(page.fields).toEqual([
      { label: 'Space', value: 'Docs' },
      { label: 'Changed by', value: 'Sam Example' },
    ]);

    const mail = await data.getItem('email', 'm 1');
    // The id stays the one the sidebar opened, so the open item still matches its pin.
    expect(mail).toMatchObject({ id: 'm 1', label: 'Launch plan', body: 'See the attached plan.' });
    expect(mail.fields).toEqual([
      { label: 'From', value: 'Sam Example — sam@example.com' },
      { label: 'To', value: 'Alex Example' },
    ]);
    await expect(data.getItem('slack', 'C1')).rejects.toThrow('cannot show "slack" items');
  });

  it('opens a chat and a file with what the list already said about them', async () => {
    const { fetch, calls } = backend({
      'GET /api/teams/chats': () => ({ chats: [{ id: '19:abc@thread.v2', topic: 'Launch' }] }),
      'GET /api/teams/chats/19:abc@thread.v2/messages': () => ({
        messages: [
          { sender_name: 'Sam Example', body: '<p>Ready when you are</p>' },
          { sender_name: '', body: 'ok' },
          { sender_name: 'Alex Example', body: '' },
        ],
      }),
      'GET /api/context/pins': () => [
        {
          source: 'onedrive',
          id: 'f1',
          label: 'Plan.docx',
          meta: { drive_id: 'b!drive', web_url: '' },
        },
      ],
      'GET /api/onedrive/items/f1': () => ({
        id: 'f1',
        name: 'Plan.docx',
        web_url: 'https://files.example.com/f1',
      }),
    });
    const { data, pins } = createAIGatorHost({ fetch });

    await data.search('teams', '');
    expect(await data.getItem('teams', '19:abc@thread.v2')).toMatchObject({
      label: 'Launch',
      body: 'Sam Example: Ready when you are\n\nSomeone: ok',
    });

    await pins.getPins();
    expect(await data.getItem('onedrive', 'f1')).toMatchObject({
      label: 'Plan.docx',
      url: 'https://files.example.com/f1',
      meta: { drive_id: 'b!drive' },
    });
    // A file on a shared drive is looked up on that drive.
    expect(calls.at(-1)).toMatchObject({
      path: '/api/onedrive/items/f1',
      search: '?drive_id=b!drive',
    });
  });

  it('keeps a OneDrive pin on its row when AI Gator stores it under another id', async () => {
    const link = 'https://files.example.com/shared/Plan.docx';
    const { fetch, calls } = backend({
      'GET /api/onedrive/recent': () => ({
        items: [{ id: 'row-1', name: 'Plan.docx', web_url: link }],
      }),
      // AI Gator resolved the file when it was pinned and kept it under the resolved id.
      'POST /api/context/pin': () => ({ pinned: true, source: 'onedrive', id: 'stored-1' }),
      'GET /api/context/pins': () => [
        {
          source: 'onedrive',
          id: 'stored-1',
          label: 'Plan.docx',
          meta: { file_path: 'Plan.docx', web_url: link, drive_id: 'b!drive' },
        },
      ],
      'GET /api/onedrive/items/stored-1': () => ({
        id: 'stored-1',
        name: 'Plan.docx',
        web_url: link,
      }),
      'DELETE /api/context/pin/onedrive/stored-1': () => ({ unpinned: true }),
    });
    const { data, pins } = createAIGatorHost({ fetch });
    const [row] = await data.search('onedrive', '');

    await pins.onPin(row!);
    // The sidebar still sees the id of the row, so the row shows as pinned.
    expect((await pins.getPins()).map((pin) => pin.id)).toEqual(['row-1']);

    // Opening and unpinning use the id AI Gator stored, on the drive it found.
    await data.getItem('onedrive', 'row-1');
    expect(calls.at(-1)).toMatchObject({
      path: '/api/onedrive/items/stored-1',
      search: '?drive_id=b!drive',
    });
    await pins.onUnpin(row!);
    expect(calls.at(-1)).toMatchObject({
      method: 'DELETE',
      path: '/api/context/pin/onedrive/stored-1',
    });

    // A later session has no memory of the row: the listed file takes the pin's id instead.
    const later = createAIGatorHost({ fetch });
    expect((await later.pins.getPins()).map((pin) => pin.id)).toEqual(['stored-1']);
    expect(await later.data.search('onedrive', '')).toEqual([
      expect.objectContaining({ id: 'stored-1', label: 'Plan.docx', url: link }),
    ]);
  });

  it('shows what the list said about a file that cannot be looked up', async () => {
    const { fetch } = backend({
      'GET /api/onedrive/recent': () => ({
        items: [{ id: 'f2', name: 'Shared.xlsx', web_url: 'https://files.example.com/f2' }],
      }),
      'GET /api/onedrive/items/f2': () =>
        Response.json({ detail: 'The resource could not be found.' }, { status: 500 }),
      'GET /api/onedrive/items/f3': () =>
        Response.json({ detail: 'The resource could not be found.' }, { status: 500 }),
    });
    const { data } = createAIGatorHost({ fetch });
    const [row] = await data.search('onedrive', '');

    expect(await data.getItem('onedrive', 'f2')).toEqual(row);
    // A file the sidebar was never told about still fails.
    await expect(data.getItem('onedrive', 'f3')).rejects.toThrow('could not be found');
  });

  it('reads, adds and removes pins in AI Gator’s pin store', async () => {
    const stored = [
      {
        source: 'jira',
        id: 'PROJ-123',
        label: 'PROJ-123: Fix login redirect',
        meta: { url: 'https://jira.example.com/browse/PROJ-123', priority: 'High' },
      },
      { source: 'slack', id: 'C1:1700000000.000100', label: 'A thread', meta: { type: 'thread' } },
    ];
    const { fetch, calls } = backend({
      'GET /api/context/pins': () => stored,
      'POST /api/context/pin': () => ({ pinned: true }),
      'DELETE /api/context/pin/onedrive/a/b c': () => ({ unpinned: true }),
    });
    const { pins } = createAIGatorHost({ fetch, contextId: 'tab-7' });

    expect(await pins.getPins()).toEqual([
      { ...stored[0], url: 'https://jira.example.com/browse/PROJ-123' },
      stored[1],
    ]);
    expect(calls[0]).toMatchObject({ path: '/api/context/pins', search: '?context_id=tab-7' });

    await pins.onPin({ source: 'email', id: 'm1', label: 'Launch plan', meta: { from: 'Sam' } });
    expect(calls[1]).toEqual({
      method: 'POST',
      path: '/api/context/pin',
      search: '',
      body: {
        source: 'email',
        id: 'm1',
        label: 'Launch plan',
        meta: { from: 'Sam' },
        context_id: 'tab-7',
      },
    });

    await pins.onUnpin({ source: 'onedrive', id: 'a/b c', label: 'Plan.docx' });
    expect(calls[2]).toMatchObject({ method: 'DELETE', search: '?context_id=tab-7' });
    expect(fetch).toHaveBeenLastCalledWith(
      '/api/context/pin/onedrive/a%2Fb%20c?context_id=tab-7',
      expect.objectContaining({ method: 'DELETE' }),
    );
    // "Use in this chat" is the page's business; the adapter leaves it to the page.
    expect(pins.onToggleUse).toBeUndefined();
  });

  it('reports AI Gator’s own error text, and passes the abort signal on', async () => {
    const { fetch, spy } = backend({
      'GET /api/jira/my-work': () =>
        Response.json({ detail: 'No Jira site is selected for this chat.' }, { status: 409 }),
      'DELETE /api/context/pin/jira/PROJ-1': () => new Response('nope', { status: 403 }),
    });
    const { data, pins } = createAIGatorHost({ fetch });
    const signal = new AbortController().signal;

    await expect(data.search('jira', '', { signal })).rejects.toThrow(
      'No Jira site is selected for this chat.',
    );
    expect(spy.mock.calls[0]![1]).toMatchObject({ signal });
    await expect(pins.onUnpin({ source: 'jira', id: 'PROJ-1', label: 'x' })).rejects.toThrow(
      'AI Gator answered 403 for /api/context/pin/jira/PROJ-1.',
    );
  });
});

describe('htmlToText', () => {
  it('keeps the words and the line breaks, and drops markup and scripts', () => {
    expect(htmlToText('<div>One<br>Two</div><p>Three &amp; four</p><style>p{}</style>')).toBe(
      'One\nTwo\nThree & four',
    );
    expect(htmlToText('')).toBe('');
  });
});
