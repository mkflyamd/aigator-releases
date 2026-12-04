const assert = require('assert');
const test = require('node:test');

const { connect, parseSse } = require('../partner-sdk/js/gator-sdk');

const FAKE = 'aigator-fake-api-key';
const BASE = 'http://127.0.0.1:8000';

function fakeFetch(handlers) {
  const calls = [];
  const fn = async (url, init = {}) => {
    const key = `${init.method || 'GET'} ${new URL(url).pathname}`;
    calls.push({ key, init });
    const handler = handlers[key];
    if (!handler) throw new Error('no handler for ' + key);
    const out = typeof handler === 'function' ? handler(init) : handler;
    const status = out.status || 200;
    const res = { ok: status < 400, status, json: async () => out.body };
    if (out.stream) {
      let i = 0;
      res.body = {
        getReader: () => ({
          read: async () =>
            i < out.stream.length
              ? { done: false, value: new TextEncoder().encode(out.stream[i++]) }
              : new Promise(() => {}),
        }),
      };
    }
    return res;
  };
  fn.calls = calls;
  return fn;
}

function memoryStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, v),
    removeItem: (k) => map.delete(k),
  };
}

function pairingHandlers(token = FAKE) {
  let polls = 0;
  return {
    'GET /api/sdk/pair/ping': { body: { gator: true } },
    'POST /api/sdk/pair/request': { status: 202, body: { id: 'p1' } },
    'GET /api/sdk/pair/status/p1': () =>
      ++polls < 2 ? { body: { state: 'pending' } } : { body: { state: 'approved', token } },
  };
}

test.afterEach(() => {
  delete globalThis.fetch;
});

test('parseSse returns whole events and keeps the partial tail', () => {
  const { events, rest } = parseSse('data: {"a":1}\n\n: ping\n\ndata: {bad\n\ndata: {"b":2');
  assert.deepStrictEqual(events, [{ a: 1 }]);
  assert.strictEqual(rest, 'data: {"b":2');
});

test('pairs, stores the token and sends it as a bearer', async () => {
  const fetch = fakeFetch({
    ...pairingHandlers(),
    'POST /api/sdk/context/pin': (init) => ({
      status: 201,
      body: { id: 'i1', ...JSON.parse(init.body), source: 'host' },
    }),
  });
  globalThis.fetch = fetch;
  const storage = memoryStorage();
  const client = await connect({ hostName: 'Synapse', pollMs: 1, storage });
  const item = await client.pin('Job 4821', 'https://synapse.example/jobs/4821');
  assert.strictEqual(item.label, 'Job 4821');
  const pairCall = fetch.calls.find((c) => c.key === 'POST /api/sdk/pair/request');
  assert.strictEqual(pairCall.init.headers['X-Gator-SDK'], '1');
  assert.deepStrictEqual(JSON.parse(pairCall.init.body), { host_name: 'Synapse' });
  const pinCall = fetch.calls.find((c) => c.key === 'POST /api/sdk/context/pin');
  assert.strictEqual(pinCall.init.headers.Authorization, 'Bearer ' + FAKE);
  assert.strictEqual(storage.getItem(`gator-sdk-token:${BASE}`), FAKE);
});

test('reuses a stored token without asking the user again', async () => {
  const fetch = fakeFetch({
    'GET /api/sdk/pair/ping': { body: { gator: true } },
    'GET /api/sdk/context': { body: { items: [{ id: 'i1', label: 'Job' }] } },
  });
  globalThis.fetch = fetch;
  const storage = memoryStorage({ [`gator-sdk-token:${BASE}`]: FAKE });
  const client = await connect({ hostName: 'Synapse', storage });
  assert.deepStrictEqual(await client.getContext(), [{ id: 'i1', label: 'Job' }]);
  assert(!fetch.calls.some((c) => c.key === 'POST /api/sdk/pair/request'));
});

test('pairs again when the stored token is rejected', async () => {
  let contextCalls = 0;
  const fetch = fakeFetch({
    ...pairingHandlers('aigator-fake-api-key'),
    'GET /api/sdk/context': () =>
      ++contextCalls === 1 ? { status: 401, body: {} } : { body: { items: [] } },
  });
  globalThis.fetch = fetch;
  const storage = memoryStorage({ [`gator-sdk-token:${BASE}`]: 'aigator-fake-api-key-stale' });
  await connect({ hostName: 'Synapse', pollMs: 1, storage });
  assert(fetch.calls.some((c) => c.key === 'POST /api/sdk/pair/request'));
  assert.strictEqual(storage.getItem(`gator-sdk-token:${BASE}`), FAKE);
});

test('pairs again when the stored token check is blocked by the browser', async () => {
  let contextCalls = 0;
  const fetch = fakeFetch({
    ...pairingHandlers(),
    'GET /api/sdk/context': () => {
      if (++contextCalls === 1) throw new TypeError('Failed to fetch');
      return { body: { items: [] } };
    },
  });
  globalThis.fetch = fetch;
  const storage = memoryStorage({ [`gator-sdk-token:${BASE}`]: 'aigator-fake-api-key-stale' });
  await connect({ hostName: 'Synapse', pollMs: 1, storage });
  assert(fetch.calls.some((c) => c.key === 'POST /api/sdk/pair/request'));
  assert.strictEqual(storage.getItem(`gator-sdk-token:${BASE}`), FAKE);
});

test('connect fails clearly when Gator is not running', async () => {
  globalThis.fetch = fakeFetch({});
  await assert.rejects(connect({ hostName: 'Synapse', storage: null }), /not running/);
});

test('connect fails when the user denies', async () => {
  globalThis.fetch = fakeFetch({
    'GET /api/sdk/pair/ping': { body: { gator: true } },
    'POST /api/sdk/pair/request': { status: 202, body: { id: 'p1' } },
    'GET /api/sdk/pair/status/p1': { body: { state: 'denied' } },
  });
  await assert.rejects(connect({ hostName: 'Synapse', pollMs: 1, storage: null }), /denied/);
});

test('openRail posts to the rail route and surfaces a 409', async () => {
  const handlers = { ...pairingHandlers(), 'POST /api/sdk/rail/open': { body: { ok: true } } };
  globalThis.fetch = fakeFetch(handlers);
  const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null });
  assert.deepStrictEqual(await client.openRail(), { ok: true });
  handlers['POST /api/sdk/rail/open'] = { status: 409, body: {} };
  await assert.rejects(client.openRail(), /409/);
});

test('listApps and openApp call the apps routes', async () => {
  const apps = [{ id: 'outlook', label: 'Outlook' }];
  const fetch = fakeFetch({
    ...pairingHandlers(),
    'GET /api/sdk/apps': { body: apps },
    'POST /api/sdk/apps/open': { body: { ok: true } },
  });
  globalThis.fetch = fetch;
  const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null });
  assert.deepStrictEqual(await client.listApps(), apps);
  assert.deepStrictEqual(await client.openApp('outlook'), { ok: true });
  const open = fetch.calls.find((c) => c.key === 'POST /api/sdk/apps/open');
  assert.deepStrictEqual(JSON.parse(open.init.body), { app_id: 'outlook' });
});

test('on("context") delivers shelf events from the stream', async () => {
  const event = { type: 'context', action: 'added', item: { id: 'i1', label: 'Job' } };
  globalThis.fetch = fakeFetch({
    ...pairingHandlers(),
    'GET /api/sdk/events': { stream: [': connected\n\n', `data: ${JSON.stringify(event)}\n\n`] },
  });
  const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null });
  const received = await new Promise((resolve) => {
    client.on('context', resolve);
  });
  assert.deepStrictEqual(received, event);
  client.close();
});

test('a throwing listener does not stop other listeners or the stream', async () => {
  const first = { type: 'context', action: 'added', item: { id: 'i1', label: 'One' } };
  const second = { type: 'context', action: 'added', item: { id: 'i2', label: 'Two' } };
  const fetch = fakeFetch({
    ...pairingHandlers(),
    'GET /api/sdk/events': {
      stream: [`data: ${JSON.stringify(first)}\n\n`, `data: ${JSON.stringify(second)}\n\n`],
    },
  });
  globalThis.fetch = fetch;
  const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null });
  client.on('context', () => {
    throw new Error('host bug');
  });
  const received = await new Promise((resolve) => {
    const seen = [];
    client.on('context', (e) => {
      seen.push(e);
      if (seen.length === 2) resolve(seen);
    });
  });
  assert.deepStrictEqual(received, [first, second]);
  assert.strictEqual(fetch.calls.filter((c) => c.key === 'GET /api/sdk/events').length, 1);
  client.close();
});

test('layout events shrink the host page and closing the strip restores it', async () => {
  const seen = [];
  const style = {
    _width: '',
    get width() {
      return this._width;
    },
    set width(v) {
      this._width = v;
      seen.push(v);
    },
  };
  globalThis.document = { documentElement: { style } };
  const events = [56, 476, 0].map((inset) => `data: ${JSON.stringify({ type: 'layout', inset })}

`);
  try {
    globalThis.fetch = fakeFetch({
      ...pairingHandlers(),
      'GET /api/sdk/events': { stream: events },
    });
    const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null });
    for (let i = 0; i < 50 && seen.length < 3; i++) {
      await new Promise((resolve) => setImmediate(resolve));
    }
    client.close();
  } finally {
    delete globalThis.document;
  }
  assert.deepStrictEqual(seen, ['calc(100% - 56px)', 'calc(100% - 476px)', '']);
});

test('reflow can be turned off', async () => {
  const style = { width: '' };
  globalThis.document = { documentElement: { style } };
  try {
    const fetch = fakeFetch(pairingHandlers());
    globalThis.fetch = fetch;
    const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null, reflow: false });
    await new Promise((resolve) => setImmediate(resolve));
    client.close();
    assert(!fetch.calls.some((c) => c.key === 'GET /api/sdk/events'));
  } finally {
    delete globalThis.document;
  }
});

test('on("composer") delivers a pin handed to the composer', async () => {
  const event = { type: 'composer', item: { id: 'i1', label: 'Quarterly numbers', url: 'https://x' } };
  globalThis.fetch = fakeFetch({
    ...pairingHandlers(),
    'GET /api/sdk/events': { stream: [`data: ${JSON.stringify(event)}

`] },
  });
  const client = await connect({ hostName: 'Synapse', pollMs: 1, storage: null });
  const received = await new Promise((resolve) => {
    client.on('composer', resolve);
  });
  assert.deepStrictEqual(received, event);
  client.close();
});
