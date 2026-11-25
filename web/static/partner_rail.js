(function () {
  const $ = (id) => document.getElementById(id);
  let csrf = null;

  async function csrfToken() {
    if (!csrf) csrf = (await (await fetch('/api/csrf')).json()).csrf_token;
    return csrf;
  }

  async function api(method, path, body) {
    const headers = { 'X-CSRF-Token': await csrfToken() };
    if (body) headers['Content-Type'] = 'application/json';
    const res = await fetch('/api/sdk' + path, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!res.ok) {
      if (res.status === 403) csrf = null;
      throw new Error(res.status === 409 ? 'Shelf is full' : 'Could not complete that. Check the URL starts with http:// or https://');
    }
    return res.json();
  }

  let lastRendered = null;
  let refreshing = false;
  let rerun = false;

  function render(items) {
    const key = JSON.stringify(items);
    if (key === lastRendered) return;
    lastRendered = key;
    const list = $('items');
    list.replaceChildren();
    for (const item of items) {
      const li = document.createElement('li');
      const text = document.createElement('div');
      const label = document.createElement('div');
      label.className = 'label';
      label.textContent = item.label;
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent = item.url ? item.source + ' - ' + item.url : item.source;
      text.append(label, meta);
      const unpin = document.createElement('button');
      unpin.type = 'button';
      unpin.textContent = 'Unpin';
      unpin.addEventListener('click', () => act(() => api('DELETE', '/context/pin/' + item.id)));
      li.append(text, unpin);
      list.append(li);
    }
  }

  async function refresh() {
    if (refreshing) {
      rerun = true;
      return;
    }
    refreshing = true;
    try {
      render((await api('GET', '/context')).items);
      $('status').textContent = '';
    } catch (e) {
      $('status').textContent = 'Gator is not reachable';
    } finally {
      refreshing = false;
      if (rerun) {
        rerun = false;
        refresh();
      }
    }
  }

  async function act(fn) {
    try {
      await fn();
      $('status').textContent = '';
    } catch (e) {
      $('status').textContent = e.message;
    }
    refresh();
  }

  $('pin-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    const body = { label: $('label').value };
    if ($('url').value.trim()) body.url = $('url').value.trim();
    act(async () => {
      await api('POST', '/context/pin', body);
      $('label').value = '';
      $('url').value = '';
    });
  });
  $('close').addEventListener('click', () => act(() => api('POST', '/rail/close')));

  refresh();
  setInterval(refresh, 2000);
})();
