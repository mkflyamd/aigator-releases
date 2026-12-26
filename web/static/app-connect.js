/* Connect apps: one registry feeds the Settings > Apps checklist and the one-app-per-step wizard. */
(function () {
  'use strict';

  const TARGETS = {
    email: {
      anchor: 'device-flow-entry',
      account: 'Microsoft 365 account',
      desc: 'Read and draft Outlook mail from chat. Signs in with your Microsoft 365 account.',
    },
    calendar: {
      anchor: 'device-flow-entry',
      account: 'Microsoft 365 account',
      desc: 'See your meetings and events from chat. Signs in with your Microsoft 365 account.',
    },
    teams: {
      anchor: 'device-flow-entry',
      account: 'Microsoft 365 account',
      desc: 'Read and send Teams messages from chat. Signs in with your Microsoft 365 account.',
    },
    onedrive: {
      anchor: 'device-flow-entry',
      account: 'Microsoft 365 account',
      desc: 'Find and open OneDrive files from chat. Signs in with your Microsoft 365 account.',
    },
    confluence: {
      anchor: 'atlassian-entry',
      account: 'Atlassian account',
      desc: 'Search and read Confluence pages from chat. Uses an Atlassian API token.',
    },
    jira: {
      anchor: 'atlassian-entry',
      account: 'Atlassian account',
      desc: 'Find and update Jira tickets from chat. Uses an Atlassian API token.',
    },
    slack: {
      anchor: 'slack-auth-entry',
      account: 'Slack account',
      desc: "Read and send Slack messages from chat. You sign in on Slack's own page.",
    },
    github: {
      anchor: 'github-entry',
      account: 'GitHub account',
      desc: 'Read GitHub repositories and pull requests from chat. Uses a personal access token.',
    },
    'g-gmail': {
      anchor: 'google-ws-entry',
      label: 'Google Workspace',
      account: 'Google account',
      desc: 'Gmail, Drive, Calendar and Docs from chat. Uses your Google account.',
    },
  };

  const APP_IDS = Object.keys(TARGETS);
  const DOCK_ICON_FILE = { email: 'outlook' };

  const label = (id) => TARGETS[id].label || (SKILL_MAP[id] && SKILL_MAP[id].label) || id;
  const isConnected = (id) => SKILL_MAP[id]?.connected === true;

  const TEAMS_GAP = 'Signed in to Microsoft 365, but Teams has no token yet. Open Teams to finish.';
  const gapFor = (id) =>
    id === 'teams' && !isConnected('teams') && isConnected('email') ? TEAMS_GAP : null;

  function orderSteps(favIds, allIds) {
    const fromDock = favIds.filter((id) => allIds.includes(id));
    return fromDock.concat(allIds.filter((id) => !fromDock.includes(id)));
  }

  const orderedIds = () => orderSteps(loadDockFavs(), APP_IDS);

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  const iconPath = (id) =>
    '/static/icons/' + (TARGETS[id].iconFile || DOCK_ICON_FILE[id] || id) + '.svg';

  function iconFor(id) {
    const img = el('img', 'ac-icon-img');
    img.alt = '';
    img.src = iconPath(id);
    return img;
  }

  function connectTo(id) {
    closeWizard();
    if (typeof window.openSettingsPanel === 'function') window.openSettingsPanel('integrations');
    const anchor = document.getElementById(TARGETS[id].anchor);
    if (!anchor) return;
    anchor.scrollIntoView({ block: 'center', behavior: 'smooth' });
    anchor.classList.add('ac-focus');
    setTimeout(() => anchor.classList.remove('ac-focus'), 1800);
    anchor.querySelector('button, input, a')?.focus({ preventScroll: true });
  }

  function openApp(id) {
    closeWizard();
    selectSkill(id);
  }

  function renderChecklist() {
    const host = document.getElementById('ac-checklist');
    if (!host) return;
    const connectedCount = APP_IDS.filter(isConnected).length;
    const focused = document.activeElement;
    const focusedId = focused && host.contains(focused) ? focused.dataset.appId : null;
    host.textContent = '';

    const head = el('div', 'ac-head');
    head.append(el('span', '', 'Apps'), el('span', '', connectedCount + ' of ' + APP_IDS.length + ' connected'));
    host.appendChild(head);

    for (const id of APP_IDS) {
      const on = isConnected(id);
      const row = el('div', 'ac-row' + (on ? '' : ' off'));
      row.appendChild(iconFor(id));
      const gap = gapFor(id);
      const body = el('div', 'ac-body');
      body.append(
        el('div', 'ac-name', label(id)),
        el('div', 'ac-sub', on ? TARGETS[id].account : gap || 'Not connected'),
      );
      row.appendChild(body);
      if (on) {
        row.appendChild(el('span', 'ac-tick', '✓ Connected'));
      } else {
        const btn = el('button', 'btn-ghost', gap ? 'Open Teams' : 'Connect');
        btn.type = 'button';
        btn.dataset.appId = id;
        btn.addEventListener('click', () => (gap ? openApp(id) : connectTo(id)));
        row.appendChild(btn);
      }
      host.appendChild(row);
    }
    if (focusedId) host.querySelector('[data-app-id="' + focusedId + '"]')?.focus();
  }

  let wizard = null;
  let steps = [];
  let index = 0;
  let openedFrom = null;
  let lastFocus = null;

  function buildWizard() {
    wizard = el('div', 'ac-overlay hidden');
    const dialog = el('div', 'ac-dialog');
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'ac-wz-title');
    const title = el('h2', '', 'Connect apps');
    title.id = 'ac-wz-title';
    const stepLine = el('p', 'ac-step');
    const appHead = el('div', 'ac-app-head');
    const iconSlot = el('div', 'ac-app-icon');
    const nameBox = el('div');
    const name = el('div', 'ac-app-name');
    const chip = el('span', 'ac-chip');
    nameBox.append(name, chip);
    appHead.append(iconSlot, nameBox);
    const desc = el('p', 'ac-desc');
    const acts = el('div', 'ac-acts');
    const buttons = el('div', 'ac-buttons');
    const links = el('div', 'ac-links');
    const open = el('button', 'ac-link');
    open.type = 'button';
    open.addEventListener('click', () => openApp(steps[index]));
    const back = el('button', 'ac-link', 'Back');
    back.type = 'button';
    back.addEventListener('click', () => go(-1));
    links.append(open, back);
    acts.append(buttons, links);
    const dots = el('div', 'ac-dots');
    dots.setAttribute('aria-hidden', 'true');
    dialog.append(title, stepLine, appHead, desc, acts, dots);
    wizard.appendChild(dialog);
    wizard._parts = { stepLine, iconSlot, name, chip, desc, buttons, open, back, dots };
    wizard.addEventListener('click', (e) => {
      if (e.target === wizard) closeWizard();
    });
    document.body.appendChild(wizard);
  }

  function button(text, cls, onClick) {
    const b = el('button', cls, text);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }

  function render(takeFocus) {
    const parts = wizard._parts;
    const id = steps[index];
    const on = isConnected(id);
    const gap = gapFor(id);
    const last = index === steps.length - 1;
    parts.stepLine.textContent =
      'Step ' + (index + 1) + ' of ' + steps.length +
      (openedFrom ? ' · Opened from the ' + label(openedFrom) + ' icon' : '');
    parts.iconSlot.textContent = '';
    parts.iconSlot.appendChild(iconFor(id));
    parts.name.textContent = label(id);
    parts.chip.textContent = '';
    parts.chip.append(el('span', 'badge-dot' + (on ? ' on' : '')), on ? 'Connected' : 'Not connected');
    parts.desc.textContent = gap || TARGETS[id].desc;
    parts.buttons.textContent = '';
    if (on) {
      parts.buttons.appendChild(button(last ? 'Done' : 'Next', 'btn-primary', () => go(1)));
    } else if (gap) {
      parts.buttons.append(
        button('Open Teams', 'btn-primary', () => openApp(id)),
        button('Skip', 'btn-ghost', () => go(1)),
        button('Later', 'btn-ghost', () => go(1)),
      );
    } else {
      parts.buttons.append(
        button('Connect', 'btn-primary', () => connectTo(id)),
        button('Skip', 'btn-ghost', () => go(1)),
        button('Later', 'btn-ghost', () => go(1)),
      );
    }
    parts.open.textContent = 'Open ' + label(id);
    parts.open.hidden = on || !!gap;
    parts.back.hidden = index === 0;
    parts.dots.textContent = '';
    steps.forEach((_, i) => parts.dots.appendChild(el('i', i <= index ? 'on' : '')));
    const primary = parts.buttons.querySelector('.btn-primary');
    if (takeFocus && primary) primary.focus();
  }

  function go(delta) {
    const next = index + delta;
    if (next < 0) return;
    if (next >= steps.length) return closeWizard();
    index = next;
    render(true);
  }

  function openWizard(startId, fromDock) {
    if (!wizard) buildWizard();
    steps = orderedIds();
    openedFrom = fromDock ? startId : null;
    if (startId) {
      index = Math.max(0, steps.indexOf(startId));
    } else {
      const firstOpen = steps.findIndex((id) => !isConnected(id));
      index = firstOpen < 0 ? 0 : firstOpen;
    }
    lastFocus = document.activeElement;
    wizard.classList.remove('hidden');
    document.addEventListener('keydown', onKeydown);
    render(true);
  }

  function closeWizard() {
    if (!wizard || wizard.classList.contains('hidden')) return;
    wizard.classList.add('hidden');
    document.removeEventListener('keydown', onKeydown);
    if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
  }

  function onKeydown(e) {
    if (e.key === 'Escape') return closeWizard();
    if (e.key !== 'Tab' || !wizard) return;
    const items = Array.from(wizard.querySelectorAll('button:not([hidden])'));
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    const inside = wizard.contains(document.activeElement);
    if (e.shiftKey && (!inside || document.activeElement === first)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (!inside || document.activeElement === last)) {
      e.preventDefault();
      first.focus();
    }
  }

  function openForDock(id) {
    if (!TARGETS[id] || isConnected(id)) return false;
    openWizard(id, true);
    return true;
  }

  function decorateDock() {
    document.querySelectorAll('#dock-favorites .dock-item[data-skill-id]').forEach((btn) => {
      const id = btn.dataset.skillId;
      if (!TARGETS[id]) return;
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
    renderChecklist();
    decorateDock();
    if (wizard && !wizard.classList.contains('hidden')) render(false);
  }

  function init() {
    document
      .getElementById('dock-connect-apps')
      ?.addEventListener('click', () => openWizard(null, false));
    refresh();
  }

  window.gatorAppConnect = {
    refresh,
    openWizard,
    openForDock,
    orderSteps,
    isConnected,
    apps: APP_IDS,
    anchorFor: (id) => TARGETS[id].anchor,
    gapFor,
    iconPath,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
