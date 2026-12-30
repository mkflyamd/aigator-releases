/* On-demand sign-in: clicking an app that isn't connected opens a modal for that one sign-in.
   The modal borrows the Settings form nodes, so their existing handlers do the work. */
(function () {
  'use strict';

  const GROUPS = {
    m365: {
      apps: ['email', 'calendar', 'teams', 'onedrive', 'onenote'],
      title: 'Sign in to Microsoft 365',
      sub: 'Also connects Calendar, Teams, OneDrive and OneNote.',
      // The code box sits above the status line.
      nodes: ['device-code-box', 'device-flow-entry'],
      primary: 'device-start-btn',
      idleText: 'Sign in with Microsoft',
      msg: 'device-msg',
    },
    atlassian: {
      apps: ['jira', 'confluence'],
      title: 'Connect Jira & Confluence',
      sub: 'One API token connects both.',
      nodes: ['atlassian-entry'],
      primary: 'atlassian-save-btn',
      msg: 'atlassian-msg',
      relabel: { 'atlassian-save-btn': 'Connect' },
    },
    slack: {
      apps: ['slack'],
      title: 'Connect Slack',
      sub: "Sign in on Slack's own page. Gator never sees your password.",
      nodes: ['slack-auth-entry'],
      primary: 'slack-signin-btn',
      msg: 'slack-auth-msg',
      relabel: { 'slack-signin-btn': 'Continue in Slack' },
    },
    github: {
      apps: ['github'],
      title: 'Connect GitHub',
      sub: 'Uses a personal access token.',
      nodes: ['github-entry'],
      primary: 'github-save-btn',
      msg: 'github-msg',
      relabel: { 'github-save-btn': 'Connect' },
    },
    google: {
      apps: [
        'g-gmail',
        'g-drive',
        'g-calendar',
        'g-docs',
        'g-sheets',
        'g-slides',
        'g-forms',
        'g-tasks',
        'g-contacts',
        'g-chat',
        'g-search',
        'g-script',
      ],
      title: 'Connect Google',
      sub: 'Gmail, Drive, Calendar, Docs, Sheets and more.',
      nodes: ['google-ws-entry'],
      primary: 'google-ws-cred-save-btn',
      msg: 'google-ws-cred-msg',
      relabel: { 'google-ws-cred-save-btn': 'Sign in with Google' },
    },
  };

  const HOWTO_SEEN_KEY = 'gatorGoogleHowtoSeen';
  const SUCCESS_MS = 1500;

  const groupKey = (id) => Object.keys(GROUPS).find((k) => GROUPS[k].apps.includes(id)) || null;
  const label = (id) => SKILL_MAP[id]?.label || id;
  const flag = (id) => SKILL_MAP[id]?.connected === true;

  function isConnected(id) {
    const key = groupKey(id);
    // Google services share one server; a service with no tools must not ask to sign in again.
    if (key === 'google') return GROUPS.google.apps.some(flag);
    if (key === 'atlassian' && window.GATOR_ATLASSIAN_MCP) return true;
    return flag(id);
  }

  let ready = false;
  let overlay = null;
  let parts = null;
  let current = null;
  let borrowed = [];
  let relabelled = [];
  let shortened = [];
  let lastFocus = null;
  let savedPane = null;
  let successTimer = null;

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function build() {
    overlay = el('div', 'ac-overlay hidden');
    const dialog = el('div', 'ac-dialog');
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'ac-title');
    const x = el('button', 'ac-x', '×');
    x.type = 'button';
    x.setAttribute('aria-label', 'Close');
    x.addEventListener('click', () => close());
    const title = el('h2');
    title.id = 'ac-title';
    const sub = el('p', 'ac-sub');
    const body = el('div', 'ac-body');
    const success = el('p', 'ac-success');
    success.setAttribute('role', 'status');
    const foot = el('div', 'ac-foot');
    const notNow = el('button', 'ac-link', 'Not now');
    notNow.type = 'button';
    notNow.addEventListener('click', () => close());
    foot.appendChild(notNow);
    dialog.append(x, title, sub, body, success, foot);
    overlay.appendChild(dialog);
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay) close();
    });
    parts = { title, sub, body, success, foot };
    document.body.appendChild(overlay);
  }

  // Moves a Settings node into the modal and leaves a marker to put it back.
  function borrow(node, into) {
    const mark = document.createElement('span');
    mark.hidden = true;
    node.parentNode.insertBefore(mark, node);
    into.appendChild(node);
    borrowed.push({ node, mark });
  }

  function returnBorrowed() {
    while (borrowed.length) {
      const { node, mark } = borrowed.pop();
      mark.parentNode.insertBefore(node, mark);
      mark.remove();
    }
  }

  // An old result is stale by the next open; a sign-in still in progress keeps its state.
  function clearOldMessage(group) {
    const msg = document.getElementById(group.msg);
    if (!msg || msg.classList.contains('si-msg--progress')) return;
    msg.textContent = '';
    msg.classList.remove('si-msg', 'si-msg--error', 'si-msg--warn', 'si-msg--ok');
    msg.removeAttribute('role');
    const primary = document.getElementById(group.primary);
    if (primary && group.idleText) primary.textContent = group.idleText;
  }

  function addGoogleHowto() {
    const hint = document.getElementById('google-ws-entry')?.querySelector('.key-hint');
    if (!hint) return;
    const howto = el('details', 'ac-howto');
    howto.open = !localStorage.getItem(HOWTO_SEEN_KEY);
    localStorage.setItem(HOWTO_SEEN_KEY, '1');
    howto.appendChild(el('summary', '', 'How to get a client ID and secret'));
    borrow(hint, howto);
    parts.body.insertBefore(howto, parts.body.firstChild);
  }

  function open(id) {
    close({ restoreFocus: false });
    if (document.getElementById('settings-drawer')?.classList.contains('is-open')) {
      window.closeDrawer?.();
    }
    if (!overlay) build();
    const key = groupKey(id);
    const group = GROUPS[key];
    current = id;
    lastFocus = document.activeElement;
    savedPane =
      typeof _hideNativePaneForOverlay === 'function' ? _hideNativePaneForOverlay() : null;

    parts.title.textContent = group.title;
    parts.sub.textContent = group.sub;
    parts.success.textContent = '';
    parts.body.hidden = false;
    parts.foot.hidden = false;
    clearOldMessage(group);
    for (const nodeId of group.nodes) {
      const node = document.getElementById(nodeId);
      if (node) borrow(node, parts.body);
    }
    const primary = document.getElementById(group.primary);
    if (primary) borrow(primary, parts.foot);
    for (const [btnId, text] of Object.entries(group.relabel || {})) {
      const btn = document.getElementById(btnId);
      if (!btn) continue;
      // The handlers rewrite textContent, so the modal's label is drawn by CSS instead.
      btn.classList.add('ac-relabel');
      btn.setAttribute('data-ac-label', text);
      btn.setAttribute('aria-label', text);
      relabelled.push(btn);
    }
    if (key === 'google') {
      addGoogleHowto();
      if (typeof _refreshGoogleWsCredentials === 'function') _refreshGoogleWsCredentials();
    }
    shortenPlaceholders();
    overlay.classList.remove('hidden');
    document.addEventListener('keydown', onKeydown);
    focusFirst(id, key);
  }

  // The modal labels its fields, so there a placeholder is only a short example.
  function shortenPlaceholders() {
    if (!isOpen()) return;
    for (const input of overlay.querySelectorAll('input')) {
      const short = input.dataset.acPlaceholder;
      if (short === undefined || shortened.some(([node]) => node === input)) continue;
      shortened.push([input, input.placeholder]);
      input.placeholder = short;
    }
  }

  function focusFirst(id, key) {
    const shown = focusable();
    const target =
      key === 'atlassian'
        ? document.getElementById('atlassian-' + id + '-sites')?.querySelector('input')
        : shown.find((n) => n.tagName === 'INPUT') ||
          shown.find((n) => n.id === GROUPS[key].primary) ||
          shown.find((n) => parts.body.contains(n));
    (target || shown[0])?.focus();
  }

  function focusable() {
    return Array.from(overlay.querySelectorAll('button, input, a, summary')).filter(
      (n) =>
        !n.disabled &&
        !n.hidden &&
        n.tabIndex !== -1 &&
        (typeof n.getClientRects !== 'function' || n.getClientRects().length > 0),
    );
  }

  function onKeydown(e) {
    if (e.key === 'Escape') return close();
    if (e.key !== 'Tab') return;
    const items = focusable();
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    const inside = overlay.contains(document.activeElement);
    if (e.shiftKey && (!inside || document.activeElement === first)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (!inside || document.activeElement === last)) {
      e.preventDefault();
      first.focus();
    }
  }

  const isOpen = () => current !== null;

  function close({ restoreFocus = true } = {}) {
    if (!isOpen()) return;
    const id = current;
    current = null;
    clearTimeout(successTimer);
    successTimer = null;
    document.removeEventListener('keydown', onKeydown);
    overlay.classList.add('hidden');
    returnBorrowed();
    for (const btn of relabelled) {
      btn.classList.remove('ac-relabel');
      btn.removeAttribute('data-ac-label');
      btn.removeAttribute('aria-label');
    }
    relabelled = [];
    for (const [input, long] of shortened) input.placeholder = long;
    shortened = [];
    parts.body.textContent = '';
    if (typeof _restoreNativePaneAfterOverlay === 'function') {
      _restoreNativePaneAfterOverlay(savedPane);
    }
    savedPane = null;
    if (!restoreFocus) return;
    // The dock is rebuilt on status changes, so the opener may be gone.
    const back =
      lastFocus && lastFocus.isConnected !== false
        ? lastFocus
        : document.querySelector('#dock-favorites .dock-item[data-skill-id="' + id + '"]');
    back?.focus();
  }

  function showSuccess() {
    if (successTimer !== null) return;
    const id = current;
    parts.body.hidden = true;
    parts.foot.hidden = true;
    parts.success.textContent = 'Connected. Opening ' + label(id) + '…';
    successTimer = setTimeout(() => {
      close({ restoreFocus: false });
      selectSkill(id);
    }, SUCCESS_MS);
  }

  // Returns true when it took over the click. Before the first status check nothing is known, so it stays out.
  function openForDock(id) {
    if (!ready || !groupKey(id) || isConnected(id)) return false;
    open(id);
    return true;
  }

  function decorateDock() {
    if (!ready) return;
    document.querySelectorAll('#dock-favorites .dock-item[data-skill-id]').forEach((btn) => {
      const id = btn.dataset.skillId;
      if (!groupKey(id)) return;
      const on = isConnected(id);
      btn.classList.toggle('dock-needs-connect', !on);
      let green = btn.querySelector('.dock-connected');
      if (on && !green) {
        green = el('span', 'dock-connected');
        btn.insertBefore(green, btn.querySelector('.grip-handle'));
      } else if (!on && green) {
        green.remove();
      }
    });
  }

  function refresh() {
    decorateDock();
    if (isOpen() && isConnected(current)) showSuccess();
  }

  function statusReady() {
    ready = true;
    refresh();
  }

  function init() {
    // Picking anything else in the dock dismisses the modal first.
    document
      .getElementById('dock')
      ?.addEventListener('click', () => close({ restoreFocus: false }), true);
  }

  window.gatorAppConnect = {
    refresh,
    statusReady,
    openForDock,
    close,
    isOpen,
    isConnected,
    shortenPlaceholders,
    groups: GROUPS,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
