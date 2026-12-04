(function () {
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
      throw new Error('Request failed');
    }
    return res.json();
  }

  const items = document.querySelectorAll('.dock-item[data-app]');

  window.setActive = function (appId) {
    for (const item of items) item.classList.toggle('active', item.dataset.app === appId);
  };

  for (const item of items) {
    item.addEventListener('click', () => {
      api('POST', '/apps/open', { app_id: item.dataset.app }).catch(() => {});
    });
  }
  document.getElementById('close').addEventListener('click', () => {
    api('POST', '/rail/close').catch(() => {});
  });
})();
