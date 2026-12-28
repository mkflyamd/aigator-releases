// Auto-approve: the composer strip, the model menu row and the Settings list.
// Everything shown here is the server's answer; nothing is kept in the browser.
(function () {
  const MENU_TEXT =
    'Gator skips prompts only for actions set to Allow. Messages, emails and invites always wait for you.';
  const NOTHING_TEXT = 'Nothing is set to Allow, so there is nothing to skip.';
  const LIST_TEXT =
    'What Gator skips in chats where auto-approve is on. Ask keeps the usual prompt.';
  const LOCKED_TEXT = 'Your administrator set this list.';
  const SAVE_FAILED = 'Could not save. Try again.';
  const CHOICES = [
    ['ask', 'Ask'],
    ['allow', 'Allow'],
  ];

  const state = { available: false, editable: true, kinds: [], on: new Set() };
  let app = { activeTabId: () => 'default', onChange() {}, openSettings() {} };
  let latest = 0;
  let turnOnFailed = null;
  let turnOffFailed = null;
  let saveFailed = null;

  const $ = (id) => document.getElementById(id);
  const make = (tag, className, text) => {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text) el.textContent = text;
    return el;
  };
  const show = (el, visible) => {
    if (el) el.hidden = !visible;
  };
  const write = (el, text) => {
    if (el) el.textContent = text;
  };

  async function call(method, url, body) {
    const send = () =>
      fetch(url, {
        method,
        headers: {
          'X-CSRF-Token': window.__CSRF_TOKEN__ || '',
          ...(body ? { 'Content-Type': 'application/json' } : {}),
        },
        body: body ? JSON.stringify(body) : undefined,
      });
    let res = await send();
    if (res.status === 403) {
      const fresh = await fetch('/api/csrf')
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null);
      if (fresh?.csrf_token) window.__CSRF_TOKEN__ = fresh.csrf_token;
      res = await send();
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  const isOn = (tabId) => state.available && state.on.has(tabId);
  const editableKinds = () => state.kinds.filter((k) => !k.locked);

  function setOnChats(ids) {
    const next = new Set(ids);
    const changed = next.size !== state.on.size || [...next].some((id) => !state.on.has(id));
    state.on = next;
    if (changed) app.onChange();
  }

  async function refresh() {
    const mine = ++latest;
    let data;
    try {
      data = await call(
        'GET',
        `/api/auto-approve?context_id=${encodeURIComponent(app.activeTabId())}`,
      );
    } catch {
      return;
    }
    if (mine !== latest) return;
    state.available = !!data.available;
    state.editable = !!data.editable;
    state.kinds = data.kinds || [];
    setOnChats(data.on_chats || []);
    render();
  }

  // For the menu and Settings being opened: old failure notes do not carry over.
  function reopen() {
    turnOnFailed = null;
    saveFailed = null;
    render();
    return refresh();
  }

  async function turn(tabId, on) {
    turnOnFailed = null;
    turnOffFailed = null;
    try {
      const res = await call('POST', '/api/auto-approve/session', { context_id: tabId, on });
      latest += 1;
      const ids = [...state.on].filter((id) => id !== tabId);
      setOnChats(res.on ? [...ids, tabId] : ids);
    } catch {
      if (on) turnOnFailed = tabId;
      else turnOffFailed = tabId;
    }
    render();
  }

  async function save(kindId, method, body) {
    saveFailed = null;
    try {
      await call(method, '/api/auto-approve/kinds', body);
    } catch {
      saveFailed = kindId;
    }
    await refresh();
    render();
  }

  function choiceGroup(kind) {
    const group = make('div', 'seg-group seg-sm');
    group.setAttribute('role', 'radiogroup');
    group.setAttribute('aria-label', kind.label);
    const buttons = CHOICES.map(([setting, text]) => {
      const checked = kind.setting === setting;
      const btn = make('button', 'seg-btn' + (checked ? ' active' : ''), text);
      btn.type = 'button';
      btn.tabIndex = checked ? 0 : -1;
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', String(checked));
      btn.setAttribute('data-aa', kind.id);
      const choose = () => {
        if (kind.setting !== setting) save(kind.id, 'POST', { id: kind.id, setting });
      };
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        choose();
      });
      return { btn, choose };
    });
    buttons.forEach(({ btn }, i) => {
      btn.addEventListener('keydown', (e) => {
        if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
        e.preventDefault();
        const other = buttons[(i + 1) % buttons.length];
        other.btn.focus();
        other.choose();
      });
      group.appendChild(btn);
    });
    return group;
  }

  function settingRow(kind) {
    const item = make('div', 'permission-mode-item');
    const text = make('div', 'permission-mode-text');
    text.append(
      make('span', 'permission-mode-label', kind.label),
      make('span', 'permission-mode-desc', kind.description),
    );
    if (saveFailed === kind.id) {
      const error = make('span', 'aa-error', SAVE_FAILED);
      error.setAttribute('role', 'alert');
      text.appendChild(error);
    }
    const value = kind.setting === 'allow' ? 'Allow' : 'Ask';
    item.append(text, state.editable ? choiceGroup(kind) : make('span', 'aa-value', value));
    return item;
  }

  function renderSettings() {
    show($('aa-settings'), state.available);
    const list = $('aa-settings-list');
    if (!list) return;
    const focused = document.activeElement?.getAttribute?.('data-aa');
    write($('aa-settings-sub'), state.editable ? LIST_TEXT : LOCKED_TEXT);
    const reset = $('aa-reset');
    if (reset) {
      reset.hidden = !state.editable;
      reset.disabled = editableKinds().every((k) => k.setting === k.default);
    }
    write($('aa-settings-error'), SAVE_FAILED);
    show($('aa-settings-error'), saveFailed === 'reset');
    const rows = editableKinds().map(settingRow);
    list.replaceChildren(...rows);
    $('aa-locked-list')?.replaceChildren(
      ...state.kinds.filter((k) => k.locked).map((k) => make('li', '', k.label)),
    );
    if (!focused) return;
    const row = rows[editableKinds().findIndex((k) => k.id === focused)];
    Array.from(row?.children[1]?.children || [])
      .find((b) => b.getAttribute('aria-checked') === 'true')
      ?.focus();
  }

  function render() {
    const tabId = app.activeTabId();
    const on = isOn(tabId);
    const nothing = editableKinds().every((k) => k.setting !== 'allow');

    show($('aa-menu'), state.available);
    const toggle = $('aa-menu-switch');
    if (toggle) {
      toggle.setAttribute('aria-checked', String(on));
      toggle.disabled = !on && nothing;
    }
    write($('aa-menu-desc'), nothing ? NOTHING_TEXT : MENU_TEXT);
    write($('aa-menu-link'), state.editable ? 'See or change the list' : 'See the list');
    write($('aa-menu-error'), 'Could not turn on auto-approve. Try again.');
    show($('aa-menu-error'), !on && turnOnFailed === tabId);

    const failed = turnOffFailed === tabId;
    show($('aa-strip'), on);
    write($('aa-strip-title'), failed ? 'Still on.' : 'Auto-approve is on');
    write($('aa-strip-sub'), failed ? 'Could not turn it off.' : 'Messages still wait for you.');
    write($('aa-strip-action'), failed ? 'Try again' : 'Turn off');

    renderSettings();
  }

  function init(hooks) {
    app = { ...app, ...hooks };
    $('aa-menu-switch')?.addEventListener('click', (e) => {
      e.stopPropagation();
      const tabId = app.activeTabId();
      turn(tabId, !isOn(tabId));
    });
    $('aa-menu-link')?.addEventListener('click', (e) => {
      e.stopPropagation();
      app.openSettings();
    });
    $('aa-strip-action')?.addEventListener('click', (e) => {
      e.preventDefault();
      turn(app.activeTabId(), false);
    });
    $('aa-reset')?.addEventListener('click', (e) => {
      e.stopPropagation();
      save('reset', 'DELETE');
    });
    window.addEventListener('focus', () => refresh());
    return refresh();
  }

  const savedLine = (labels) => (labels?.length ? `Auto-approved: ${labels.join(', ')}` : '');

  window.GatorAutoApprove = { init, refresh, reopen, render, isOn, savedLine };
})();
