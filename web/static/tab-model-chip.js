// tab-model-chip.js - the model chip beside an agent tab's title, and its menu (model list,
// Keep open switch). Lives in the tab strip, outside xterm, so it never changes the row count.
//
// Loaded before tp-generic-agent-terminal.js, which calls in through window.tabModelChip.

(function () {
  const COUNTDOWN_WINDOW_S = 180;
  const IDLE_SUSPEND_S = 1800;

  const FAMILY = { opus: 'Opus', sonnet: 'Sonnet', haiku: 'Haiku' };
  const MODEL_ID = /^claude-(opus|sonnet|haiku)-(\d+)(?:-(\d+))?/;

  function modelLabel(id) {
    if (!id) return '';
    const m = MODEL_ID.exec(id);
    if (!m) return id;
    return FAMILY[m[1]] + ' ' + m[2] + (m[3] ? '.' + m[3] : '');
  }

  function shortModelName(id) {
    const m = MODEL_ID.exec(id || '');
    return m ? FAMILY[m[1]] : id || '';
  }

  // Tenths of a GB, integer arithmetic so 5 x 0.97 reads 4.9 and 3 x 0.55 reads 1.6.
  function memoryRange(n) {
    return Math.floor((n * 55) / 10) / 10 + '-' + Math.floor((n * 97 + 5) / 10) / 10 + ' GB';
  }

  function keptCountText(kept) {
    if (kept < 3) return null;
    return kept + ' tabs kept open, about ' + memoryRange(kept);
  }

  function keepAskText(kept) {
    return (
      kept + ' tabs are already kept open, about ' + memoryRange(kept) + '. Keep this one open too?'
    );
  }

  function countdownText(remainingS) {
    if (remainingS == null || remainingS > COUNTDOWN_WINDOW_S || remainingS < 0) return null;
    const s = Math.floor(remainingS);
    return 'Suspends in ' + Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }

  // Seconds left before the 30-minute idle timer suspends a terminal, from the idle time
  // the agent reported. Null when the terminal is not idle.
  function idleRemaining(state, nowMs) {
    if (!state || state.state !== 'idle' || !state.at) return null;
    return IDLE_SUSPEND_S - (nowMs / 1000 - state.at);
  }

  function chipLabel(o) {
    if (!o.claude) return { text: o.agentName || '', title: o.agentName || '', pinned: false };
    if (o.loading) return { text: 'Model...', title: 'Model for this tab', pinned: false };
    if (o.failed)
      return {
        text: "Couldn't change model. Try again.",
        title: 'Model for this tab',
        pinned: false,
      };
    const label = modelLabel(o.model) || 'Model';
    const text = o.narrow
      ? shortModelName(o.model) || label
      : label + (o.pinned ? ' (pinned)' : '');
    return {
      text,
      title: o.model ? 'Model for this tab: ' + o.model : 'Model for this tab',
      pinned: !!o.pinned,
    };
  }

  function footnoteText(o) {
    if (o.failed) return "Couldn't change model. Try again.";
    if (o.keepFailed) return "Couldn't turn on Keep open. Try again.";
    if (o.loading) return 'Changing model...';
    if (o.busy) return 'Agent is working. Change after this reply.';
    if (o.pinned) return 'Set by ANTHROPIC_MODEL. Your choice may reset on restart.';
    return '';
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  // The chip: a button when the tab runs Claude, a plain label for other agents.
  function buildChip(o) {
    const label = chipLabel(o);
    const chip = o.claude
      ? el('button', 'gtp-tab-chip')
      : el('span', 'gtp-tab-chip gtp-tab-chip--readonly');
    if (o.claude) {
      chip.type = 'button';
      chip.setAttribute('aria-haspopup', 'menu');
      chip.setAttribute('aria-expanded', 'false');
    }
    chip.title = label.title;
    if (label.pinned) chip.classList.add('gtp-tab-chip--pinned');
    chip.appendChild(el('span', 'gtp-tab-chip-text', label.text));
    const remaining = countdownText(o.remaining);
    if (remaining && !o.keepOpen) {
      chip.classList.add('gtp-tab-chip--warn');
      chip.appendChild(el('span', 'gtp-tab-chip-dot'));
      chip.appendChild(el('span', 'gtp-tab-chip-countdown', remaining));
    }
    if (o.claude) chip.appendChild(el('span', 'gtp-tab-chip-caret', '▾'));
    return chip;
  }

  // The menu: model radio items, then the Keep open switch with its memory notes.
  function buildMenu(o) {
    const menu = el('div', 'gtp-new-menu gtp-chip-menu');
    menu.setAttribute('role', 'menu');
    menu.setAttribute('aria-label', 'Model for this tab');
    const items = [];
    const focusable = () => items.filter((n) => !n.disabled);

    const models = o.models || [];
    models.forEach((m) => {
      const item = el('button', 'gtp-new-menu-item gtp-chip-model');
      item.type = 'button';
      item.setAttribute('role', 'menuitemradio');
      const checked = m.id === o.model;
      item.setAttribute('aria-checked', checked ? 'true' : 'false');
      item.textContent = (checked ? '✓ ' : '   ') + (m.label || modelLabel(m.id) || m.id);
      item.title = m.id;
      item.disabled = !!o.busy;
      if (o.busy) item.classList.add('gtp-chip-model--busy');
      item.addEventListener('click', () => {
        if (item.disabled) return;
        o.close();
        o.onPick(m.id);
      });
      items.push(item);
      menu.appendChild(item);
    });

    const foot = footnoteText(o);
    if (foot) menu.appendChild(el('div', 'gtp-chip-foot', foot));

    const keep = el('button', 'gtp-new-menu-item gtp-chip-keep');
    keep.type = 'button';
    keep.setAttribute('role', 'switch');
    keep.setAttribute('aria-checked', o.keepOpen ? 'true' : 'false');
    keep.appendChild(
      el('span', 'gtp-chip-keep-label', (o.keepOpen ? 'On  ' : 'Off  ') + 'Keep open'),
    );
    keep.appendChild(
      el('span', 'gtp-chip-keep-sub', 'Stays running. Uses about 550-970 MB while open.'),
    );
    items.push(keep);
    menu.appendChild(keep);

    const kept = keptCountText(o.keptCount || 0);
    if (kept) menu.appendChild(el('div', 'gtp-chip-foot gtp-chip-memory', kept));

    const ask = el('div', 'gtp-chip-ask');
    ask.hidden = true;
    ask.appendChild(el('div', 'gtp-chip-ask-text', keepAskText(o.keptCount || 0)));
    const cancel = el('button', 'gtp-chip-ask-cancel', 'Cancel');
    cancel.type = 'button';
    const confirm = el('button', 'gtp-chip-ask-confirm', 'Keep open');
    confirm.type = 'button';
    ask.append(cancel, confirm);
    menu.appendChild(ask);

    const toggleKeep = () => {
      if (keep.disabled) return;
      if (!o.keepOpen && (o.keptCount || 0) >= 5) {
        ask.hidden = false;
        confirm.focus();
        return;
      }
      o.close();
      o.onKeepOpen(!o.keepOpen);
    };
    keep.addEventListener('click', toggleKeep);
    cancel.addEventListener('click', () => {
      ask.hidden = true;
      keep.focus();
    });
    confirm.addEventListener('click', () => {
      o.close();
      o.onKeepOpen(true);
    });

    menu.addEventListener('keydown', (e) => {
      const list = focusable();
      if (!list.length) return;
      const at = list.indexOf(document.activeElement);
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const step = e.key === 'ArrowDown' ? 1 : -1;
        list[(at + step + list.length) % list.length].focus();
      } else if (e.key === 'Home') {
        e.preventDefault();
        list[0].focus();
      } else if (e.key === 'End') {
        e.preventDefault();
        list[list.length - 1].focus();
      }
    });

    return { menu, first: focusable()[0] || null };
  }

  // The screen a suspended tab shows: the reason, then Resume or Resume with Keep open.
  function buildSuspended(o) {
    const box = el('div', 'oc-restart-overlay gtp-suspended');
    box.appendChild(
      el(
        'div',
        'oc-restart-msg',
        o.claude
          ? 'This tab was suspended to save memory. A running Claude tab uses about 550-970 MB. Your conversation is saved.'
          : 'This tab was suspended to save memory. Your conversation is saved.',
      ),
    );
    const row = el('div', 'gtp-suspended-actions');
    const resume = el('button', 'oc-restart-btn', 'Resume');
    resume.type = 'button';
    resume.addEventListener('click', () => o.onResume());
    row.appendChild(resume);
    if (o.claude) {
      const keep = el('button', 'oc-restart-btn gtp-suspended-keep', 'Keep open and resume');
      keep.type = 'button';
      keep.addEventListener('click', () => o.onKeepAndResume());
      row.appendChild(keep);
      box.appendChild(row);
      box.appendChild(el('div', 'gtp-suspended-cost', 'Keeping it open uses 550-970 MB.'));
    } else {
      box.appendChild(row);
    }
    return box;
  }

  window.tabModelChip = {
    modelLabel,
    shortModelName,
    memoryRange,
    keptCountText,
    keepAskText,
    countdownText,
    idleRemaining,
    chipLabel,
    footnoteText,
    buildChip,
    buildMenu,
    buildSuspended,
  };
})();
