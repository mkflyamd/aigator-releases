// tab-model-chip.js - the ribbon over the first row of a Claude tab's terminal (model dropdown,
// Keep open switch, idle countdown), the model menu it opens, and the suspended screen. The ribbon
// floats and reserves no height, so it never changes the terminal's row count.
//
// Loaded before tp-generic-agent-terminal.js, which calls in through window.tabModelChip.

(function () {
  const COUNTDOWN_WINDOW_S = 180;
  const COUNTDOWN_LAST_S = 30;
  const IDLE_SUSPEND_S = 1800;
  const KEEP_TOTAL_AT = 3;
  const KEEP_ASK_AT = 5;
  const KEEP_TIP =
    'Keep this tab running. It is never suspended, and uses about 550-970 MB while open.';
  const KEEP_FAILED = "Couldn't change Keep open. Try again.";
  const MODEL_FAILED = "Couldn't change model. Try again.";
  const TITLE_SAVED = 'Your last /model choice. Gator starts this tab on it.';
  const TITLE_PINNED =
    'No /model choice saved yet. The ANTHROPIC_MODEL setting picked this model. Choose one with /model.';

  const FAMILY = { opus: 'Opus', sonnet: 'Sonnet', haiku: 'Haiku' };
  const MODEL_ID = /^claude-(opus|sonnet|haiku)-(\d+)(?:-(\d+))?/;
  let seq = 0;

  // Settings and /model write ids like claude-sonnet-5-5; the profile lists Claude-Sonnet-5.5.
  function sameModel(a, b) {
    const key = (v) =>
      String(v || '')
        .toLowerCase()
        .replace(/[.\-_\s]/g, '');
    return !!a && !!b && key(a) === key(b);
  }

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

  // 550-970 MB per kept tab, rounded half up to a tenth of a GB: 3 tabs read 1.7-2.9 GB, 5 tabs
  // read 2.8-4.9 GB. Whole-number maths keeps the halves exact.
  function memoryRange(n) {
    const gb = (mbPer) => (Math.floor((n * mbPer + 50) / 100) / 10).toFixed(1);
    return gb(550) + '-' + gb(970) + ' GB';
  }

  function keepTipText(kept) {
    if (kept < KEEP_TOTAL_AT) return KEEP_TIP;
    return KEEP_TIP + '\n' + kept + ' tabs are kept open, using about ' + memoryRange(kept) + '.';
  }

  function keepAskText(kept) {
    return (
      kept +
      ' tabs are already kept open, using about ' +
      memoryRange(kept) +
      '. Keep this one open too?'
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

  // What the dropdown button reads: "Model <name>", or a state in its place.
  function modelText(o) {
    if (o.failed) return { lead: '', full: MODEL_FAILED, short: MODEL_FAILED, failed: true };
    if (o.loading) return { lead: '', full: 'Changing model...', short: 'Changing...' };
    return { lead: 'Model', full: modelLabel(o.model), short: shortModelName(o.model) };
  }

  function modelTitle(o) {
    if (o.source === 'saved') return TITLE_SAVED;
    if (o.source === 'pinned') return TITLE_PINNED;
    return o.model ? 'Model for this tab: ' + o.model : 'Model for this tab';
  }

  function footnoteText(o) {
    if (o.failed) return MODEL_FAILED;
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

  function setClass(node, name, on) {
    if (on) node.classList.add(name);
    else node.classList.remove(name);
  }

  // The "Keep this one open too?" confirmation, shared by the ribbon and the suspended screen.
  // Focus starts on Cancel, and Esc cancels.
  function buildKeepAsk(onCancel, onConfirm) {
    const id = 'gtp-keep-ask-' + ++seq;
    const box = el('div', 'gtp-chip-ask');
    box.hidden = true;
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-label', 'Keep this tab open?');
    box.setAttribute('aria-describedby', id);
    const text = el('div', 'gtp-chip-ask-text');
    text.id = id;
    const row = el('div', 'gtp-chip-ask-row');
    const cancel = el('button', 'gtp-chip-ask-cancel', 'Cancel');
    cancel.type = 'button';
    const confirm = el('button', 'gtp-chip-ask-confirm', 'Keep open');
    confirm.type = 'button';
    row.append(cancel, confirm);
    box.append(text, row);
    cancel.addEventListener('click', onCancel);
    confirm.addEventListener('click', onConfirm);
    box.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      onCancel();
    });
    return {
      box,
      cancel,
      confirm,
      open(kept) {
        text.textContent = keepAskText(kept);
        box.hidden = false;
        cancel.focus();
      },
      close() {
        box.hidden = true;
      },
    };
  }

  // Unmanaged agents get a hint-only ribbon: what the tab needs from the user
  // (its own sign-in) instead of a model dropdown.
  function buildHintRibbon(o) {
    const root = el('div', 'gtp-ribbon gtp-ribbon-hint');
    root.setAttribute('role', 'status');
    const note = el('span', 'gtp-ribbon-note', o.signinHint);
    note.title = o.signinHint;
    root.append(note);
    return {
      el: root,
      update(next) {
        if (next && next.signinHint !== undefined) {
          note.textContent = next.signinHint;
          note.title = next.signinHint;
        }
      },
    };
  }

  // The ribbon: model dropdown button on the left, Keep open switch (with the idle countdown)
  // on the right. update() changes it in place so a focused control keeps its focus.
  function buildRibbon(initial) {
    if (initial.signinHint) return buildHintRibbon(initial);
    const n = ++seq;
    const tipId = 'gtp-ribbon-tip-' + n;
    let cur = initial;
    let announced = 0;
    let said = null;

    const root = el('div', 'gtp-ribbon');
    root.setAttribute('role', 'group');
    root.setAttribute('aria-label', 'Model and Keep open');

    const modelBtn = el('button', 'gtp-ribbon-model');
    modelBtn.type = 'button';
    modelBtn.setAttribute('aria-haspopup', 'listbox');
    modelBtn.setAttribute('aria-expanded', 'false');
    const lead = el('span', 'gtp-ribbon-lead');
    const full = el('span', 'gtp-ribbon-name gtp-ribbon-name-full');
    const short = el('span', 'gtp-ribbon-name gtp-ribbon-name-short');
    const caret = el('span', 'gtp-ribbon-caret', '▾');
    caret.setAttribute('aria-hidden', 'true');
    modelBtn.append(lead, full, short, caret);
    modelBtn.addEventListener('click', () => cur.onOpenMenu());

    const note = el('span', 'gtp-ribbon-note');
    note.setAttribute('aria-hidden', 'true');
    const dot = el('span', 'gtp-ribbon-dot');
    dot.setAttribute('aria-hidden', 'true');

    const keep = el('label', 'toggle-switch gtp-ribbon-keep');
    const input = el('input');
    input.type = 'checkbox';
    input.setAttribute('role', 'switch');
    input.setAttribute('aria-describedby', tipId);
    const track = el('span', 'toggle-track');
    keep.append(input, track, el('span', 'gtp-ribbon-keep-label', 'Keep open'));
    const tip = el('span', 'visually-hidden');
    tip.id = tipId;
    const live = el('span', 'visually-hidden');
    live.setAttribute('aria-live', 'polite');

    const closeAsk = () => {
      ask.close();
      input.focus();
    };
    const ask = buildKeepAsk(closeAsk, () => {
      closeAsk();
      cur.onKeepOpen(true);
    });
    input.addEventListener('change', () => {
      const want = !!input.checked;
      if (want && !cur.keepOpen && (cur.keptCount || 0) >= KEEP_ASK_AT) {
        input.checked = false;
        ask.open(cur.keptCount || 0);
        return;
      }
      cur.onKeepOpen(want);
    });

    root.append(modelBtn, note, dot, keep, tip, live, ask.box);

    function say(text) {
      if (text === said) return;
      said = text;
      live.textContent = text || '';
    }

    function update(next) {
      cur = next;
      const t = modelText(next);
      lead.textContent = t.lead;
      full.textContent = t.full;
      short.textContent = t.short;
      modelBtn.title = modelTitle(next);
      setClass(modelBtn, 'gtp-ribbon-model--failed', !!t.failed);

      const countdown = next.keepOpen ? null : countdownText(next.remaining);
      const keepFailed = next.keepFailed ? KEEP_FAILED : null;
      note.textContent = keepFailed || countdown || '';
      setClass(note, 'gtp-ribbon-note--fail', !!keepFailed);
      setClass(note, 'gtp-ribbon-note--warn', !!countdown);
      dot.hidden = !countdown || !!keepFailed;
      input.checked = !!next.keepOpen;
      const tipText = keepTipText(next.keptCount || 0);
      tip.textContent = tipText;
      keep.title = tipText;

      // The text ticks every second; a screen reader hears it once on entering the last three
      // minutes and once at the last thirty seconds.
      if (countdown == null) announced = 0;
      else {
        const level = Math.floor(next.remaining) <= COUNTDOWN_LAST_S ? 2 : 1;
        if (level > announced) {
          announced = level;
          said = null;
          say(countdown);
        }
      }
      const failure = t.failed ? MODEL_FAILED : keepFailed;
      if (failure) say(failure);
      else if (countdown == null) say(null);
    }

    update(initial);
    return {
      el: root,
      modelBtn,
      keepInput: input,
      ask,
      update,
      setExpanded(open) {
        modelBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
      },
    };
  }

  // The model menu: a search box over a filtered, scrolling list. Focus stays in the search box;
  // the highlighted row is announced through aria-activedescendant.
  function buildMenu(o) {
    const id = 'gtp-chip-list-' + ++seq;
    const menu = el('div', 'gtp-new-menu gtp-chip-menu');

    const search = el('input', 'gtp-chip-search');
    search.type = 'text';
    search.placeholder = 'Search models';
    search.autocomplete = 'off';
    search.setAttribute('role', 'combobox');
    search.setAttribute('aria-label', 'Search models');
    search.setAttribute('aria-autocomplete', 'list');
    search.setAttribute('aria-expanded', 'true');
    search.setAttribute('aria-controls', id);
    search.setAttribute('aria-activedescendant', '');

    const text = footnoteText(o);
    const foot = el('div', 'gtp-chip-foot', text);
    foot.hidden = !text;

    const list = el('div', 'pin-popover-list gtp-chip-list');
    list.id = id;
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', 'Models');

    const empty = el('div', 'gtp-chip-empty', 'No models match');
    empty.hidden = true;

    const rows = (o.models || []).map((m, i) => {
      const name = m.label || modelLabel(m.id) || m.id;
      const row = el('div', 'gtp-new-menu-item gtp-chip-model');
      row.id = id + '-' + i;
      row.setAttribute('role', 'option');
      const selected = sameModel(m.id, o.model);
      row.setAttribute('aria-selected', selected ? 'true' : 'false');
      if (o.busy) {
        row.setAttribute('aria-disabled', 'true');
        row.classList.add('gtp-chip-model--busy');
      }
      row.title = m.id;
      row.appendChild(el('span', 'gtp-chip-check', selected ? '✓' : ''));
      row.appendChild(el('span', 'gtp-chip-model-name', name));
      row.addEventListener('mousedown', (e) => e.preventDefault());
      row.addEventListener('click', () => pick(m.id));
      list.appendChild(row);
      return { m, row, haystack: (name + ' ' + m.id).toLowerCase() };
    });

    let active = null;

    function pick(modelId) {
      if (o.busy) return;
      o.close();
      o.onPick(modelId);
    }

    function visible() {
      return rows.filter((r) => !r.row.hidden);
    }

    function highlight(next) {
      if (active) active.row.classList.remove('gtp-chip-model--active');
      active = next;
      if (active) active.row.classList.add('gtp-chip-model--active');
      search.setAttribute('aria-activedescendant', active ? active.row.id : '');
    }

    function reveal() {
      if (active && active.row.scrollIntoView) active.row.scrollIntoView({ block: 'nearest' });
    }

    function filter() {
      const q = search.value.trim().toLowerCase();
      rows.forEach((r) => (r.row.hidden = !r.haystack.includes(q)));
      const shown = visible();
      empty.hidden = shown.length > 0;
      highlight(shown[0] || null);
      reveal();
    }

    function move(step) {
      const shown = visible();
      if (!shown.length) return;
      const at = shown.indexOf(active);
      const next =
        at < 0 ? (step > 0 ? 0 : shown.length - 1) : (at + step + shown.length) % shown.length;
      highlight(shown[next]);
      reveal();
    }

    search.addEventListener('input', filter);
    menu.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        move(e.key === 'ArrowDown' ? 1 : -1);
      } else if (e.key === 'Enter') {
        e.preventDefault();
        if (active) pick(active.m.id);
      } else if (
        e.key &&
        e.key.length === 1 &&
        !e.ctrlKey &&
        !e.metaKey &&
        !e.altKey &&
        e.target !== search
      ) {
        search.focus();
      }
    });

    menu.append(search, foot, list, empty);
    highlight(rows.find((r) => r.m.id === o.model) || rows[0] || null);
    empty.hidden = rows.length > 0;
    return { menu, search, reveal };
  }

  // The screen a suspended tab shows: the reason, then Resume or Keep open and resume. With 5 or
  // more tabs already kept open, Keep open and resume asks first.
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
    box.appendChild(row);
    if (!o.claude) return box;

    const keep = el('button', 'oc-restart-btn gtp-suspended-keep', 'Keep open and resume');
    keep.type = 'button';
    const ask = buildKeepAsk(
      () => {
        ask.close();
        keep.focus();
      },
      () => {
        ask.close();
        o.onKeepAndResume();
      },
    );
    keep.addEventListener('click', () => {
      const kept = typeof o.keptCount === 'function' ? o.keptCount() : o.keptCount || 0;
      if (kept >= KEEP_ASK_AT) ask.open(kept);
      else o.onKeepAndResume();
    });
    row.appendChild(keep);
    box.appendChild(ask.box);
    box.appendChild(el('div', 'gtp-suspended-cost', 'Keeping it open uses 550-970 MB.'));
    return box;
  }

  window.tabModelChip = {
    modelLabel,
    shortModelName,
    memoryRange,
    keepTipText,
    keepAskText,
    countdownText,
    idleRemaining,
    modelText,
    modelTitle,
    footnoteText,
    buildRibbon,
    buildMenu,
    buildSuspended,
  };
})();
