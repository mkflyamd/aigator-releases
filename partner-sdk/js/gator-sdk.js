(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.GatorSDK = api;
})(typeof self !== 'undefined' ? self : this, function () {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function parseSse(buffer) {
    const parts = buffer.split('\n\n');
    const rest = parts.pop();
    const events = [];
    for (const part of parts) {
      const data = part
        .split('\n')
        .filter((line) => line.startsWith('data: '))
        .map((line) => line.slice(6))
        .join('\n');
      if (!data) continue;
      try {
        events.push(JSON.parse(data));
      } catch {}
    }
    return { events, rest };
  }

  function defaultStorage() {
    try {
      return typeof localStorage === 'undefined' ? null : localStorage;
    } catch {
      return null;
    }
  }

  async function discover(ports) {
    for (const port of ports) {
      const base = 'http://127.0.0.1:' + port;
      try {
        const res = await fetch(base + '/api/sdk/pair/ping', { signal: AbortSignal.timeout(800) });
        if (res.ok && (await res.json()).gator === true) return base;
      } catch {}
    }
    return null;
  }

  function request(base, token, method, path, body, signal) {
    const headers = { Authorization: 'Bearer ' + token };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    return fetch(base + '/api/sdk' + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  }

  async function pair(base, hostName, pollMs, timeoutMs) {
    const res = await fetch(base + '/api/sdk/pair/request', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Gator-SDK': '1' },
      body: JSON.stringify({ host_name: hostName }),
    });
    if (!res.ok) throw new Error('Gator refused the pairing request (' + res.status + ')');
    const { id } = await res.json();
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const status = await (await fetch(base + '/api/sdk/pair/status/' + id)).json();
      if (status.state === 'approved') {
        if (status.token) return status.token;
        throw new Error('The pairing token was already delivered; connect again');
      }
      if (status.state === 'denied') throw new Error('The user denied the connection');
      if (status.state === 'expired' || status.state === 'unknown') {
        throw new Error('The pairing request expired');
      }
      await sleep(pollMs);
    }
    throw new Error('Timed out waiting for the user to allow the connection');
  }

  // Shrinks the host page's own layout so the docked strip never covers its content.
  function makeReflow() {
    const root = typeof document !== 'undefined' ? document.documentElement : null;
    let saved = null;
    return (px) => {
      if (!root) return;
      if (!px) {
        if (saved) root.style.width = saved.width;
        saved = null;
        return;
      }
      if (!saved) saved = { width: root.style.width };
      root.style.width = 'calc(100% - ' + px + 'px)';
    };
  }

  function makeClient(base, token, reflow) {
    const listeners = new Set();
    let controller = null;
    let streaming = false;
    let closed = false;

    async function call(method, path, body) {
      const res = await request(base, token, method, path, body);
      if (!res.ok) throw new Error('Gator ' + method + ' ' + path + ' failed (' + res.status + ')');
      return res.json();
    }

    async function stream() {
      if (streaming) return;
      streaming = true;
      while (!closed && listeners.size) {
        controller = new AbortController();
        try {
          const res = await request(base, token, 'GET', '/events', undefined, controller.signal);
          if (!res.ok) throw new Error('events ' + res.status);
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          let buffer = '';
          while (!closed && listeners.size) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const parsed = parseSse(buffer);
            buffer = parsed.rest;
            for (const event of parsed.events) {
              if (event.type === 'context' || event.type === 'composer' || event.type === 'layout') {
                listeners.forEach((l) => {
                  if (l.name !== event.type) return;
                  try { l.cb(event); } catch {}
                });
              }
            }
          }
        } catch {}
        if (!closed && listeners.size) await sleep(2000);
      }
      streaming = false;
    }

    function subscribe(name, cb) {
      const entry = { name, cb };
      listeners.add(entry);
      stream();
      return () => {
        listeners.delete(entry);
        if (!listeners.size && controller) controller.abort();
      };
    }

    if (reflow) subscribe('layout', (event) => reflow(event.inset));

    return {
      openRail: () => call('POST', '/rail/open', {}),
      closeRail: () => call('POST', '/rail/close', {}),
      listApps: () => call('GET', '/apps'),
      openApp: (id) => call('POST', '/apps/open', { app_id: id }),
      getContext: async () => (await call('GET', '/context')).items,
      pin: (label, url = '') => call('POST', '/context/pin', { label, url }),
      unpin: (id) => call('DELETE', '/context/pin/' + encodeURIComponent(id)),
      on(name, cb) {
        if (name !== 'context' && name !== 'composer') throw new Error('Unknown event: ' + name);
        return subscribe(name, cb);
      },
      close() {
        closed = true;
        listeners.clear();
        if (controller) controller.abort();
      },
    };
  }

  async function connect({
    hostName,
    ports = [8000, 8002],
    pollMs = 1000,
    pairTimeoutMs = 120000,
    storage,
    reflow = true,
  } = {}) {
    if (!hostName) throw new Error('hostName is required');
    const base = await discover(ports);
    if (!base) throw new Error('Gator is not running');
    const store = storage === undefined ? defaultStorage() : storage;
    const key = 'gator-sdk-token:' + base;
    let token = store && store.getItem(key);
    if (token) {
      // A restarted Gator has no grant for this origin, so the browser blocks the call
      // (preflight without CORS headers) and fetch throws instead of returning 401.
      const check = await request(base, token, 'GET', '/context').catch(() => null);
      if (!check || !check.ok) {
        store.removeItem(key);
        token = null;
      }
    }
    if (!token) {
      token = await pair(base, hostName, pollMs, pairTimeoutMs);
      if (store) store.setItem(key, token);
    }
    return makeClient(base, token, reflow && typeof document !== 'undefined' ? makeReflow() : null);
  }

  return { connect, parseSse };
});
