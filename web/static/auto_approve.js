// Auto approve: the composer switch, the countdown on approval cards and the Settings list.
// The server only marks a card. This page presses Allow, and only while that chat is in Auto approve.
(function () {
  const AUTO_TITLE = 'Covered requests approve themselves after 5 seconds. Shift+Tab to switch.';
  const ASK_TITLE = 'Cards wait for your answer. Shift+Tab to switch.';
  const NONE_TITLE = 'Nothing is set to Allow. Click to choose in Settings.';
  const AUTO_SPOKEN = 'Auto approve. Covered requests approve themselves after 5 seconds.';
  const ASK_SPOKEN = 'Ask first. Cards wait for your answer.';
  // The last button on every card is the one that refuses; cards word it differently.
  const runningText = (scope, refuse) =>
    `Approves itself${scope === 'tab' ? ' for this tab' : ''} after 5 seconds. ${refuse.textContent} to stop.`;
  const PAUSED_TEXT = 'Paused. It goes on when you leave this card.';
  const DONE_TEXT = 'Approved automatically.';
  const LIST_TEXT =
    'In Auto approve mode, a request set to Allow approves itself after 5 seconds. Ask waits for you.';
  const LOCKED_TEXT = 'Your administrator set this list.';
  const SAVE_FAILED = 'Could not save. Try again.';
  const SWITCH_FAILED = 'Still auto approving. Could not switch.';
  const SCOPE_WORDS = { once: 'Allow once', tab: 'Allow in this tab' };
  const CHOICES = [
    ['ask', 'Ask'],
    ['allow', 'Allow'],
  ];

  const state = { available: false, editable: true, kinds: [] };
  let app = {
    activeTabId: () => 'default',
    openSettings() {},
    suggesting: () => false,
    notify() {},
    waiting() {},
  };
  let latest = 0;
  let saveFailed = null;

  const timers = new Map(); // card id -> countdown
  const taken = new Map(); // tab id -> labels approved since the reply last listed them
  const approvedCalls = new Set();
  const seen = new Set(); // card ids; a replayed event must not start a new countdown
  const asking = new Map(); // tab id -> true for Ask first; also holds when storage is full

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
    if (el && el.textContent !== text) el.textContent = text;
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

  const editableKinds = () => state.kinds.filter((k) => !k.locked);
  const nothingAllowed = () => editableKinds().every((k) => k.setting !== 'allow');

  const modeKey = (tabId) => `tab-mode-${tabId}`;

  function asks(tabId) {
    if (!asking.has(tabId)) asking.set(tabId, localStorage.getItem(modeKey(tabId)) === 'ask');
    return asking.get(tabId);
  }

  function setAsk(tabId, ask) {
    asking.set(tabId, ask);
    try {
      if (ask) localStorage.setItem(modeKey(tabId), 'ask');
      else localStorage.removeItem(modeKey(tabId));
    } catch {
      /* storage full: the mode still holds until the page is closed */
    }
  }

  const copyMode = (from, to) => setAsk(to, asks(from));

  const isAuto = (tabId) => state.available && !nothingAllowed() && !asks(tabId);

  function toggle() {
    if (!state.available) return;
    if (nothingAllowed()) {
      app.openSettings();
      return;
    }
    const tabId = app.activeTabId();
    const ask = !asks(tabId);
    setAsk(tabId, ask);
    if (ask) {
      stop(tabId);
      takeBack(tabId);
    }
    renderMode();
    write($('aa-announce'), ask ? ASK_SPOKEN : AUTO_SPOKEN);
  }

  // Ask first also takes back what countdowns already approved in that chat.
  async function takeBack(tabId) {
    // An approval already on its way has to land first.
    await Promise.all([...timers.values()].filter((e) => e.tabId === tabId).map((e) => e.settled));
    try {
      await call('POST', '/api/auto-approve/ask-first', { context_id: tabId });
    } catch {
      setAsk(tabId, false);
      renderMode();
      write($('aa-announce'), SWITCH_FAILED);
      app.notify(SWITCH_FAILED);
    }
  }

  function renderMode() {
    show($('aa-hint'), state.available);
    const button = $('aa-mode');
    if (!button) return;
    show(button, state.available);
    const none = nothingAllowed();
    const ask = none || asks(app.activeTabId());
    button.classList.toggle('ask', ask);
    button.classList.toggle('off', none);
    write($('aa-mode-label'), ask ? 'Ask first' : 'Auto approve');
    // Narrow composers shorten the label to the first word (#320, see the
    // composer-top container query in style.css) — keep the full name in the
    // tooltip and aria-label so the mode stays readable where it matters.
    const shortLabel = $('aa-mode-label-short');
    if (shortLabel) write(shortLabel, ask ? 'Ask' : 'Auto');
    button.title =
      (ask ? 'Ask first' : 'Auto approve') +
      '. ' +
      (none ? NONE_TITLE : ask ? ASK_TITLE : AUTO_TITLE);
    button.setAttribute('aria-label', ask ? 'Ask first' : 'Auto approve');
  }

  /* ── Countdown ─────────────────────────────────────── */

  function countdown(cardId, tabId, data, approve) {
    const timer = data?.countdown;
    if (timers.has(cardId)) return true;
    if (!timer || seen.has(cardId)) return false;
    seen.add(cardId);
    if (asks(tabId)) return false;
    const entry = {
      tabId,
      approve,
      scope: timer.scope,
      total: timer.seconds * 1000,
      left: timer.seconds * 1000,
      label: data.auto_label,
      callId: data.call_id,
      at: Date.now(),
      firing: false,
      ui: null,
    };
    entry.interval = setInterval(() => tick(cardId, entry), 100);
    timers.set(cardId, entry);
    return true;
  }

  // A card that left the page cannot report that the pointer left it.
  const paused = ({ ui }) => !!ui && ui.card.isConnected !== false && (ui.hover || ui.focus);

  function tick(cardId, entry) {
    const now = Date.now();
    if (!paused(entry)) entry.left -= now - entry.at;
    entry.at = now;
    if (entry.left <= 0) fire(cardId);
    else paint(entry);
  }

  function paint(entry) {
    const { ui } = entry;
    if (!ui) return;
    const label = `${ui.base} · ${Math.ceil(entry.left / 1000)}s`;
    write(ui.button, label);
    ui.button.style.setProperty('--aa-p', `${Math.round(100 - (100 * entry.left) / entry.total)}%`);
    write(ui.note, paused(entry) ? PAUSED_TEXT : runningText(entry.scope, ui.buttons.at(-1)));
  }

  function disable(ui, disabled) {
    [...ui.buttons, ui.button].forEach((b) => (b.disabled = disabled));
  }

  function restore(ui) {
    if (ui.added) ui.button.remove();
    else {
      ui.button.textContent = ui.own;
      ui.button.classList.remove('aa-count');
      ui.button.removeAttribute('aria-label');
    }
    ui.note.remove();
  }

  async function fire(cardId, byHand = false) {
    const entry = timers.get(cardId);
    if (!entry || entry.firing) return;
    entry.firing = true;
    clearInterval(entry.interval);
    if (entry.ui) disable(entry.ui, true);
    entry.settled = (async () => entry.approve(entry.scope, byHand))().catch(() => false);
    const ok = await entry.settled;
    timers.delete(cardId);
    if (!ok) {
      if (entry.ui) {
        disable(entry.ui, false);
        restore(entry.ui);
      }
      markWaiting(entry);
      return;
    }
    if (!byHand) {
      if (entry.callId) approvedCalls.add(entry.callId);
      if (entry.label) {
        if (!taken.has(entry.tabId)) taken.set(entry.tabId, new Set());
        taken.get(entry.tabId).add(entry.label);
      }
    }
    if (entry.ui) {
      entry.ui.actions.remove();
      entry.ui.also?.remove();
      if (byHand) entry.ui.note.remove();
      else write(entry.ui.note, DONE_TEXT);
    }
  }

  // Draws the countdown on a card: `buttons` are its Allow and Deny buttons, `actions` the row holding them,
  // `also` a line that only makes sense while the card waits.
  function attach(cardId, { card, buttons, actions, also }) {
    const entry = timers.get(cardId);
    if (!entry) return false;
    let button = buttons.find((b) => b.dataset.scope === entry.scope);
    const added = !button;
    if (added) {
      // Relabelling another button would leave a click on it granting more than it says.
      button = make('button', buttons[0].className, SCOPE_WORDS[entry.scope]);
      button.type = 'button';
      button.style.cssText = buttons[0].style.cssText;
      button.addEventListener('click', (e) => {
        e.stopPropagation();
        fire(cardId, true);
      });
      actions.prepend(button);
    }
    const note = make('div', 'aa-foot');
    note.setAttribute('role', 'status');
    card.appendChild(note);
    const ui = { card, buttons, actions, also, button, added, note, own: button.textContent };
    ui.base = ui.own;
    entry.ui = ui;
    card.addEventListener('pointerenter', () => (ui.hover = true));
    card.addEventListener('pointerleave', () => (ui.hover = false));
    card.addEventListener('focusin', () => (ui.focus = true));
    card.addEventListener('focusout', (e) => {
      ui.focus = !!e.relatedTarget && card.contains(e.relatedTarget);
    });
    buttons.forEach((b) => b.addEventListener('click', () => cancel(cardId)));
    button.classList.add('aa-count');
    button.setAttribute('aria-label', ui.base);
    if (entry.firing) disable(ui, true);
    paint(entry);
    return true;
  }

  const isCounting = (cardId) => timers.has(cardId);

  function cancel(cardId) {
    const entry = timers.get(cardId);
    if (!entry || entry.firing) return;
    clearInterval(entry.interval);
    timers.delete(cardId);
    if (entry.ui) restore(entry.ui);
  }

  // A card left waiting in a chat that is not on screen has to say so.
  function markWaiting({ tabId }) {
    if (tabId !== app.activeTabId()) app.waiting(tabId);
  }

  // Stops a countdown the person did not answer.
  function halt(cardId) {
    const entry = timers.get(cardId);
    if (!entry || entry.firing) return;
    cancel(cardId);
    markWaiting(entry);
  }

  function stop(tabId) {
    [...timers].forEach(([cardId, entry]) => {
      if (entry.tabId === tabId) cancel(cardId);
    });
  }

  function forgetTab(tabId) {
    stop(tabId);
    taken.delete(tabId);
    setAsk(tabId, false);
    asking.delete(tabId);
  }

  const note = (data, tabId) => (data?.auto_note && !asks(tabId) ? data.auto_note : '');

  function take(tabId) {
    const labels = [...(taken.get(tabId) || [])];
    taken.delete(tabId);
    return labels;
  }

  const wasApproved = (callId) => approvedCalls.has(callId);

  /* ── Settings ──────────────────────────────────────── */

  async function refresh() {
    const mine = ++latest;
    let data;
    try {
      data = await call('GET', '/api/auto-approve');
    } catch {
      return;
    }
    if (mine !== latest) return;
    state.available = !!data.available;
    state.editable = !!data.editable;
    state.kinds = data.kinds || [];
    render();
  }

  // Settings being opened: old failure notes do not carry over.
  function reopen() {
    saveFailed = null;
    render();
    return refresh();
  }

  async function save(kindId, method, body) {
    saveFailed = null;
    // Anything but a change to Allow may take a countdown's permission away.
    if (body?.setting !== 'allow') [...timers.keys()].forEach(halt);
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
    renderMode();
    renderSettings();
  }

  function init(hooks) {
    app = { ...app, ...hooks };
    $('aa-mode')?.addEventListener('click', (e) => {
      e.preventDefault();
      toggle();
    });
    $('chat-input')?.addEventListener('keydown', (e) => {
      if (e.key !== 'Tab' || !e.shiftKey || e.defaultPrevented) return;
      if (e.ctrlKey || e.altKey || e.metaKey) return;
      if (!state.available || nothingAllowed() || app.suggesting()) return;
      e.preventDefault();
      toggle();
    });
    $('aa-reset')?.addEventListener('click', (e) => {
      e.stopPropagation();
      save('reset', 'DELETE');
    });
    window.addEventListener('focus', () => refresh());
    // Another window may only tighten: a removed key also means it closed its copy of the chat.
    window.addEventListener('storage', (e) => {
      if (!e.key?.startsWith(modeKey('')) || e.newValue === null) return;
      const tabId = e.key.slice(modeKey('').length);
      asking.delete(tabId);
      if (asks(tabId)) {
        [...timers].filter(([, t]) => t.tabId === tabId).forEach(([cardId]) => halt(cardId));
      }
      renderMode();
    });
    return refresh();
  }

  const savedLine = (labels) => (labels?.length ? `Auto-approved: ${labels.join(', ')}` : '');

  window.GatorAutoApprove = {
    init,
    refresh,
    reopen,
    render,
    isAuto,
    toggle,
    countdown,
    attach,
    isCounting,
    cancel,
    stop,
    forgetTab,
    copyMode,
    note,
    take,
    wasApproved,
    savedLine,
  };
})();
