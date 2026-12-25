// Remote control in the header: a gator eye beside the address bar, its popover, and a window-level banner.
// The server owns the state; this file only shows it and sends the switch, the away list, Restart, Send anyway and Drop.
(function (root) {
  'use strict';

  const POLL_MS = 15000;
  const POPOVER_SHADOW = 16;
  const WINDOW_SECONDS = 12 * 3600;
  const HINT = ['In Teams or Slack, send ', '@gator/hi', ' to see commands.'];
  const OFF_COPY = 'Message Gator from Teams and Slack. It turns itself off after 12 hours.';
  const FIRST_RUN_KEY = 'gator.remote-pill.sheet-seen';
  const FIRST_RUN_COPY =
    'Gator replies only in your own Teams and Slack chat. Everything else it would send stays a draft until you approve it.';
  const SETTINGS_LINK = 'Open Settings > Remote';
  const LIVE = ['on', 'warn_1h', 'warn_15m', 'connection_failed'];
  const TIPS = {
    off: 'Remote control: Off',
    needs: 'Remote control: Needs attention. A session needs you.',
    fail: 'Remote control: Needs attention. A session could not be woken.',
    held: 'Remote control: Needs attention. A message is held.',
  };
  const HEADLINES = {
    on: ['ok', 'On'],
    low: ['wait', 'Turns off soon'],
    needs: ['wait', 'A session needs you'],
    fail: ['wait', 'A session could not be woken'],
    held: ['wait', 'A message is held'],
  };
  const PICK_TITLE = 'Pick sessions to start';
  const NO_SESSIONS =
    'No sessions are open. Gator still answers in your chat. Open a session in AI Gator, or add one that is not running.';
  const PICK_FOOTER =
    'Lasts until you turn Remote off, or 12 hours. Keeps this computer awake while Remote control is on.';
  const NOT_RUNNING_NOTE = 'Not running · resumes when you confirm';
  const NEW_NOT_ADDED = 'New sessions aren’t added automatically.';
  const AWAY_WORDS = {
    open: ['ok', 'Open'],
    asleep: ['', 'Asleep, will wake'],
    ended: ['wait', 'Ended, restart from chat'],
    not_running: ['', 'Not running'],
  };
  const isRunning = (row) => row.state === 'open' || row.state === 'asleep';
  const sessionCount = (n) => n + (n === 1 ? ' session' : ' sessions');
  const CHANNEL_COPY = {
    teams: ['Teams', 'Your own chat'],
    slack: ['Slack', 'Your own direct message'],
  };

  const EYE =
    '<svg aria-hidden="true" class="gator-eye" data-state="off" width="20" height="20" viewBox="2 4 20 20">' +
    '<path d="M3.5 16.5V13.5C3.5 11.4 5 10 7 10C7.2 8 8.6 6.5 10.5 6.5C12.4 6.5 13.8 8 14 10C15.2 10.5 16.5 10.4 17.4 10.1C17.6 9 18.4 8.4 19.3 8.4C20.2 8.4 20.9 9 21 10V12.6C21 13.8 20.4 14.5 19.5 14.5H12.5L11.5 16.5Z M7.8 9.2a2.7 2.7 0 1 0 5.4 0a2.7 2.7 0 1 0 -5.4 0Z" fill="currentColor" fill-rule="evenodd"/>' +
    '<circle class="pupil" cx="10.5" cy="9.2" r="1.51"/>' +
    '<circle class="lid" cx="10.5" cy="9.2" r="2.75" fill="currentColor"/>' +
    '<path d="M1.5 19q2.6-2.2 5.2 0t5.2 0 5.2 0 5.2 0" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/>' +
    '</svg>';

  function minutesLeft(seconds) {
    const total = Math.max(1, Math.floor(seconds / 60));
    const hours = Math.floor(total / 60);
    return hours ? hours + ' h ' + (total % 60) + ' min' : total + ' min';
  }

  // Replies can be blocked while a window is still running; the switch must still be able to turn it off.
  const REPLY_BLOCKS = {
    replies_off: {
      headline: 'On, replies off',
      note: 'Replies in your own chat are off, so Gator cannot answer you.',
      tip: 'Replies are off.',
      link: 'Turn on in Settings > Remote',
    },
    replies_blocked_admin: {
      headline: 'On, blocked by admin',
      note: 'Your admin has turned off replies from chat.',
      tip: 'Your admin has turned off replies from chat.',
      link: null,
    },
  };

  function windowOpen(status) {
    return status.armed_at != null || (status.channels || []).some((c) => c.armed);
  }

  // What the popover says while Remote control is off. `blocked` means the switch cannot be turned on.
  // A block on arming wins over the way the last window ended, but keeps its "Ended after 12 h" line.
  function setupFor(state, reason, blockedBy) {
    const own = setupOwn(state, reason);
    if (!blockedBy || own.blocked || state === 'expiring') return own;
    return { ...setupOwn(blockedBy, null), reason: own.reason };
  }

  function setupOwn(state, reason) {
    switch (state) {
      case 'not_set_up':
        return {
          blocked: true,
          reason: null,
          body: 'Connect Teams or Slack to use Remote control.',
          action: { kind: 'button', label: SETTINGS_LINK },
        };
      case 'replies_off':
        return {
          blocked: true,
          reason: null,
          body: 'Replies to your own chat are off, so Gator could not answer you.',
          action: { kind: 'link', label: 'Turn on in Settings > Remote' },
        };
      case 'replies_blocked_admin':
        return {
          blocked: true,
          reason: null,
          body: 'Your admin has turned off replies from chat.',
          action: null,
        };
      case 'expired':
        return { blocked: false, reason: 'Ended after 12 h', body: OFF_COPY, action: null };
      case 'stopped_from_chat':
        return { blocked: false, reason: 'Stopped from chat', body: OFF_COPY, action: null };
      case 'off':
        return { blocked: false, reason: null, body: OFF_COPY, action: null };
      default:
        return {
          blocked: false,
          reason: reason || null,
          body: reason ? null : OFF_COPY,
          action: null,
        };
    }
  }

  function waited(seconds) {
    return Math.max(1, Math.round(seconds / 60)) + ' min';
  }

  // `elapsed` is how many seconds passed since the status was fetched.
  function viewModel(status, elapsed) {
    if (!status) return null;
    const replies =
      REPLY_BLOCKS[status.state] && windowOpen(status) ? REPLY_BLOCKS[status.state] : null;
    const live = LIVE.includes(status.state) || !!replies;
    const held = status.held || [];
    const failed = status.failed || [];
    const needs = status.needs_you || [];
    const down = status.state === 'connection_failed';
    const low = status.state === 'warn_1h' || status.state === 'warn_15m';
    const remaining =
      live && status.expires_at ? Math.max(0, status.expires_at - status.now - (elapsed || 0)) : 0;
    let key = 'off';
    if (live)
      key = held.length
        ? 'held'
        : failed.length || down
          ? 'fail'
          : needs.length
            ? 'needs'
            : low
              ? 'low'
              : 'on';
    const left = minutesLeft(remaining);
    const vm = {
      key,
      live,
      eye: key === 'off' ? 'off' : key === 'on' ? 'on' : 'warn',
      dot: key === 'off' ? '' : key === 'on' && !replies ? 'ok' : 'warn',
      tip:
        (key === 'off'
          ? TIPS.off
          : key === 'on' || key === 'low'
            ? 'Remote control: ' +
              (key === 'on' && !replies ? 'On' : 'Needs attention') +
              ', ' +
              left +
              ' left'
            : TIPS[key]) +
        (replies ? (key === 'on' || key === 'low' ? '. ' : ' ') + replies.tip : ''),
      replies,
      headline: replies && key === 'on' ? ['wait', replies.headline] : HEADLINES[key],
      left: left + ' left',
      pct: Math.min(100, Math.max(0, Math.round((remaining / WINDOW_SECONDS) * 100))),
      reason: status.reason || null,
      state: status.state,
      setup: live ? null : setupFor(status.state, status.reason, status.blocked_by),
      held: held[0] || null,
      failed: failed[0] || null,
      needs: needs[0] || null,
      down: down ? status.reason : null,
      channels: live
        ? (status.channels || []).map((c) => {
            const copy = CHANNEL_COPY[c.name] || [c.name, ''];
            const broken = down && status.reason && status.reason.includes(copy[0]);
            const text = !c.enabled
              ? 'Off'
              : !c.armed
                ? 'Stopped'
                : broken
                  ? 'Cannot connect'
                  : 'Connected';
            return {
              label: copy[0],
              sub: copy[1],
              text,
              dot: !c.enabled ? '' : c.armed && !broken ? 'ok' : 'wait',
            };
          })
        : [],
      activity: live ? (status.activity || []).slice(0, 3) : [],
      banner: null,
    };
    if (!live) {
      vm.banner = null;
    } else if (vm.held) {
      vm.banner = {
        id: 'held:' + vm.held.session_id,
        text:
          'Held: ‘' +
          vm.held.preview +
          '’ for ' +
          vm.held.project +
          '. A half-written message is waiting in that session.',
        actions: ['send', 'drop'],
      };
    } else if (vm.failed) {
      vm.banner = {
        id: 'fail:' + vm.failed.id,
        text:
          'Remote control: ' +
          vm.failed.short +
          ' could not be woken, so nothing sent to it arrives.',
        actions: [],
      };
    } else if (down) {
      vm.banner = { id: 'fail:connection', text: 'Remote control: ' + status.reason, actions: [] };
    } else if (low) {
      vm.banner = {
        id: 'low',
        text: 'Remote control turns off in ' + left + '. Sessions stop when the time is up.',
        actions: ['restart'],
      };
    }
    return vm;
  }

  // A dismissal only lasts while the same banner is showing, so a later hold or low-time warning shows again.
  function pruneDismissed(dismissed, vm) {
    const current = vm && vm.banner ? vm.banner.id : null;
    dismissed.forEach((id) => {
      if (id !== current) dismissed.delete(id);
    });
  }

  function create(env) {
    const doc = env.document;
    const buttons = new Set();
    let status = null;
    let fetchedAt = 0;
    let popover = null;
    let anchor = null;
    let banner = null;
    let message = null;
    let busy = false;
    let firstRun = false;
    let away = null;
    let picking = false;
    let pick = { ticked: null, showIdle: false };
    const dismissed = new Set();

    const nowSeconds = () => env.now() / 1000;
    const suppressed = () => !!(env.suppressed && env.suppressed());
    const notifyDismissed = () => env.onDismissedChange && env.onDismissedChange([...dismissed]);
    const model = () => {
      const vm = viewModel(status, status ? nowSeconds() - fetchedAt : 0);
      if (vm && picking && !vm.live) {
        vm.eye = 'warn';
        vm.dot = 'warn';
        vm.tip = 'Remote control: ' + PICK_TITLE;
      }
      return vm;
    };

    function el(tag, className, text) {
      const node = doc.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = text;
      return node;
    }

    function button(label, className, onClick) {
      const b = el('button', className, label);
      b.type = 'button';
      b.addEventListener('click', onClick);
      return b;
    }

    async function call(method, url, body) {
      const res = await env.fetch(url, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      return { ok: res.ok, data };
    }

    function take(data) {
      status = data;
      fetchedAt = nowSeconds();
    }

    async function refresh() {
      try {
        const { ok, data } = await call('GET', '/api/remote/status');
        if (ok) take(data);
      } catch (_) {
        return;
      }
      const vm = model();
      if (popover && vm && vm.live) await loadAway();
      render();
    }

    async function loadAway() {
      try {
        const { ok, data } = await call('GET', '/api/remote/away');
        if (ok) away = data;
        return ok;
      } catch (_) {
        return false;
      }
    }

    async function act(method, url, body, lead, onOk) {
      if (busy) return false;
      busy = true;
      message = null;
      try {
        const { ok, data } = await call(method, url, body);
        if (ok) {
          take(data);
          if (onOk) onOk(data);
        } else
          message = {
            lead,
            text:
              data && typeof data.detail === 'string'
                ? data.detail
                : 'That did not work. Try again.',
          };
      } catch (_) {
        message = { lead, text: 'That did not work. Try again.' };
      }
      busy = false;
      if (!message) await refresh();
      render();
      return !message;
    }

    const toggle = (vm) =>
      vm.live
        ? act('POST', '/api/remote/disarm')
        : act('POST', '/api/remote/arm', undefined, 'Could not turn on');
    const restart = () => act('POST', '/api/remote/restart');

    async function startPicker() {
      if (picking) {
        picking = false;
        render();
        return;
      }
      message = null;
      if (!(await loadAway())) {
        message = { lead: 'Could not turn on', text: 'That did not work. Try again.' };
        render();
        return;
      }
      const rows = away.sessions || [];
      pick = {
        ticked: new Set(rows.filter((r) => r.preticked).map((r) => r.session_id)),
        showIdle: !rows.some(isRunning),
      };
      picking = true;
      render();
    }

    function rememberFirstRun() {
      try {
        if (env.storage) env.storage.setItem(FIRST_RUN_KEY, '1');
      } catch (_) {
        /* the panel just shows again next time */
      }
    }

    function togglePick(row) {
      if (!pick.ticked.delete(row.session_id)) pick.ticked.add(row.session_id);
      paintPopover();
    }

    function confirmPick() {
      const known = new Set((away.sessions || []).map((r) => r.session_id));
      const ids = [...pick.ticked].filter((id) => known.has(id));
      return act('POST', '/api/remote/away', { session_ids: ids }, 'Could not turn on', (data) => {
        away = data.away || null;
        picking = false;
        pick = { ticked: null, showIdle: false };
        rememberFirstRun();
      });
    }

    function toggleAway(row) {
      const ids = away.sessions.filter((r) => r.chosen).map((r) => r.session_id);
      const next = row.chosen
        ? ids.filter((id) => id !== row.session_id)
        : [...ids, row.session_id];
      row.chosen = !row.chosen;
      paintPopover();
      const lead = 'Could not change your list';
      act('POST', '/api/remote/away', { session_ids: next }, lead, (data) => {
        away = data.away || away;
      }).then((ok) => {
        if (!ok) loadAway().then(paintPopover);
      });
    }

    function awayRow(row, checked, note, onToggle) {
      const li = el('li', 'rc-arow');
      const box = button('', 'rc-check', () => onToggle(row));
      box.setAttribute('role', 'checkbox');
      box.setAttribute('aria-checked', String(checked));
      box.setAttribute('aria-label', row.name);
      const info = el('span', 'rc-ainfo');
      info.append(el('b', '', row.name));
      if (row.new) info.append(el('i', 'rc-new', 'New'));
      info.append(el('span', 'rc-aproj', row.project_id));
      const [dot, word] = AWAY_WORDS[row.state] || AWAY_WORDS.not_running;
      const state = el('em');
      state.append(el('i', 'rc-sdot ' + dot), note || word);
      li.append(box, info, state);
      if (row.warning) li.append(el('p', 'rc-awarn', row.warning));
      return li;
    }

    function awayList(rows, isChecked, note, onToggle) {
      const list = el('ul', 'rc-away');
      rows.forEach((row) => list.append(awayRow(row, isChecked(row), note, onToggle)));
      return list;
    }

    function idleLink(count, onClick) {
      return button('Add a session that is not running (' + count + ')', 'rc-link', onClick);
    }

    function showIdleToggle() {
      pick.showIdle = !pick.showIdle;
      paintPopover();
    }

    function pickerPanel() {
      const rows = (away && away.sessions) || [];
      const open = rows.filter(isRunning);
      const idle = rows.filter((r) => !isRunning(r));
      const ticked = (r) => pick.ticked.has(r.session_id);
      const panel = el('div', 'rc-pick');
      panel.append(el('b', '', PICK_TITLE));
      if (open.length) panel.append(awayList(open, ticked, null, togglePick));
      else panel.append(el('p', 'rc-note', NO_SESSIONS));
      if (idle.length) {
        panel.append(idleLink(idle.length, showIdleToggle));
        if (pick.showIdle) panel.append(awayList(idle, ticked, NOT_RUNNING_NOTE, togglePick));
      }
      const resumes = idle.filter(ticked).length;
      if (resumes)
        panel.append(
          el('p', 'rc-note', 'Gator resumes ' + sessionCount(resumes) + ' when you confirm.'),
        );
      const n = pick.ticked.size;
      const label = n ? 'Confirm ' + sessionCount(n) : 'Turn on without sessions';
      panel.append(
        actions(button(label, 'rc-btn-sm pri', confirmPick)),
        el('p', 'rc-note', PICK_FOOTER),
      );
      return panel;
    }

    function awayPanel() {
      const rows = away.sessions || [];
      const mine = rows.filter((r) => r.chosen);
      const others = rows.filter((r) => !r.chosen && isRunning(r));
      const idle = rows.filter((r) => !r.chosen && !isRunning(r));
      const panel = el('div', 'rc-awaybox');
      const checked = (r) => !!r.chosen;
      if (mine.length)
        panel.append(el('div', 'rc-pl', 'On your list'), awayList(mine, checked, null, toggleAway));
      if (others.length)
        panel.append(
          el('div', 'rc-pl', 'Not on your list'),
          awayList(others, checked, null, toggleAway),
        );
      if (idle.length) {
        panel.append(idleLink(idle.length, showIdleToggle));
        if (pick.showIdle) panel.append(awayList(idle, checked, null, toggleAway));
      }
      panel.append(el('p', 'rc-note', NEW_NOT_ADDED));
      return panel;
    }
    const resolveHeld = (action, vm) =>
      act('POST', '/api/remote/held/' + action, { session_id: vm.held.session_id });

    function paintButton(b, vm) {
      b.hidden = !vm || suppressed();
      if (!vm) return;
      b.setAttribute('aria-label', vm.tip);
      if (env.titleTips) b.title = vm.tip;
      b.setAttribute('aria-expanded', String(!!popover && anchor === b));
      b.classList.toggle('is-open', !!popover && anchor === b);
      b.querySelector('.gator-eye').setAttribute('data-state', vm.eye);
      b.querySelector('.rc-dot').className = 'rc-dot' + (vm.dot ? ' ' + vm.dot : '');
      b.querySelector('.rc-tip').textContent = vm.tip;
    }

    function makeButton() {
      const b = el('button', 'rc-btn');
      b.type = 'button';
      b.hidden = true;
      b.setAttribute('aria-haspopup', 'dialog');
      b.innerHTML = EYE;
      b.append(el('i', 'rc-dot'), el('span', 'rc-tip'));
      b.querySelector('.rc-tip').setAttribute('role', 'tooltip');
      b.addEventListener('click', () =>
        popover && anchor === b ? closePopover(false) : openPopover(b),
      );
      buttons.add(b);
      paintButton(b, model());
      return b;
    }

    function eyeIcon(state) {
      const wrap = el('span', 'rc-pop-eye');
      wrap.innerHTML = EYE;
      wrap.firstChild.setAttribute('data-state', state);
      return wrap;
    }

    function buildPopover(vm) {
      const pop = el('div', 'rc-pop');
      pop.setAttribute('role', 'dialog');
      pop.setAttribute('aria-label', 'Remote control');
      if ((vm.key !== 'off' && vm.key !== 'on') || vm.replies || picking) pop.dataset.t = 'warn';
      if (vm.replies && vm.key === 'on') pop.dataset.bar = 'ok';
      if (firstRun && (vm.live || vm.setup.blocked)) firstRun = false;
      const head = el('div', 'rc-ph');
      const sw = el('button', 'rc-switch');
      sw.type = 'button';
      sw.setAttribute('role', 'switch');
      sw.setAttribute('aria-checked', String(vm.live));
      sw.setAttribute('aria-label', 'Remote control');
      if (vm.setup && vm.setup.blocked) sw.setAttribute('aria-disabled', 'true');
      sw.addEventListener('click', () => {
        if (vm.setup && vm.setup.blocked) return;
        if (!vm.live && !firstRunSeen()) {
          firstRun = true;
          paintPopover();
          const go = popover && popover.querySelector('.rc-first .pri');
          if (go) go.focus();
          return;
        }
        if (vm.live) toggle(vm);
        else startPicker();
      });
      head.append(eyeIcon(vm.eye), el('b', '', 'Remote control'), sw);
      pop.append(head);
      if (message) {
        if (message.lead) pop.append(el('p', 'rc-note w', message.lead));
        pop.append(messageText(message.text));
      }
      if (!vm.live) {
        const setup = vm.setup;
        if (picking) {
          pop.append(pickerPanel());
        } else if (firstRun) {
          pop.append(firstRunPanel());
        } else {
          if (setup.reason) pop.append(el('p', 'rc-note w', setup.reason));
          if (setup.body) pop.append(el('p', 'rc-note', setup.body));
          if (setup.action && setup.action.kind === 'button')
            pop.append(actions(button(setup.action.label, 'rc-btn-sm', openSettings)));
          if (setup.action && setup.action.kind === 'link')
            pop.append(button(setup.action.label, 'rc-link', openSettings));
        }
      } else {
        const state = el('div', 'rc-ps');
        const word = el('span', 'rc-pst');
        word.append(el('i', 'rc-sdot ' + vm.headline[0]), vm.headline[1]);
        const time = el('span', 'rc-ptl', vm.left);
        time.setAttribute('role', 'timer');
        state.append(word, time);
        const bar = el('div', 'rc-bar');
        const fill = el('i');
        fill.style.width = vm.pct + '%';
        bar.append(fill);
        pop.append(state, bar);
        if (vm.replies) {
          pop.append(el('p', 'rc-note w', vm.replies.note));
          if (vm.replies.link) pop.append(button(vm.replies.link, 'rc-link', openSettings));
        }
        if (vm.key === 'low') {
          pop.append(
            el(
              'p',
              'rc-note w',
              'Sessions stop when the 12 hours end. Restart to keep them going.',
            ),
          );
          pop.append(actions(button('Restart 12 hours', 'rc-btn-sm pri', restart)));
        }
        if (vm.key === 'needs') {
          pop.append(
            el(
              'p',
              'rc-note',
              vm.needs.short +
                ' has waited ' +
                waited(vm.needs.waited) +
                '. Answer in AI Gator or in your chat.',
            ),
          );
        }
        if (vm.key === 'fail') {
          pop.append(
            el(
              'p',
              'rc-note w',
              vm.failed
                ? vm.failed.short +
                    ' could not be woken, so nothing sent to it arrives. Restart it in AI Gator.'
                : vm.down,
            ),
          );
        }
        if (vm.key === 'held') {
          pop.append(
            el(
              'p',
              'rc-note w',
              '‘' +
                vm.held.preview +
                '’ is held for ' +
                vm.held.project +
                '. A half-written message is waiting in that session.',
            ),
          );
          pop.append(
            actions(
              button('Send anyway', 'rc-btn-sm pri', () => resolveHeld('send-anyway', vm)),
              button('Drop', 'rc-btn-sm', () => resolveHeld('cancel', vm)),
            ),
          );
        }
        const list = el('ul', 'rc-chs');
        vm.channels.forEach((c) => {
          const li = el('li');
          const status = el('em');
          status.append(el('i', 'rc-sdot ' + c.dot), c.text);
          li.append(el('b', '', c.label), el('span', '', c.sub), status);
          list.append(li);
        });
        pop.append(list);
        if (away && away.confirmed) pop.append(awayPanel());
        if (vm.activity.length) {
          pop.append(el('div', 'rc-pl', 'Recent activity'));
          const acts = el('ul', 'rc-act');
          vm.activity.forEach((a) => {
            const li = el('li');
            li.append(el('time', '', env.clock(a.at * 1000)), a.text);
            acts.append(li);
          });
          pop.append(acts);
        }
      }
      const hint = el('p', 'rc-hint');
      HINT.forEach((part, i) =>
        hint.append(i % 2 ? el('code', '', part) : doc.createTextNode(part)),
      );
      pop.append(hint);
      return pop;
    }

    function messageText(text) {
      const p = el('p', message.lead ? 'rc-note' : 'rc-note w');
      const at = text.match(/Settings(?: > Remote)?/);
      if (!at) {
        p.append(text);
        return p;
      }
      p.append(
        text.slice(0, at.index),
        button(at[0], 'rc-link', openSettings),
        text.slice(at.index + at[0].length),
      );
      return p;
    }

    function firstRunSeen() {
      try {
        return !!(env.storage && env.storage.getItem(FIRST_RUN_KEY));
      } catch (_) {
        return false;
      }
    }

    function firstRunPanel() {
      const panel = el('div', 'rc-first');
      panel.append(
        el('b', '', 'Before you turn this on'),
        el('p', 'rc-note', FIRST_RUN_COPY),
        actions(
          button('Turn on', 'rc-btn-sm pri', () => {
            firstRun = false;
            startPicker();
          }),
          button('Not now', 'rc-btn-sm', dismissFirstRun),
        ),
      );
      return panel;
    }

    function dismissFirstRun() {
      firstRun = false;
      paintPopover();
      const sw = popover && popover.querySelector('.rc-switch');
      if (sw) sw.focus();
    }

    function openSettings() {
      closePopover(false);
      if (env.openSettings) env.openSettings('remote');
      const tab = doc.querySelector('.smodal-tab[data-tab="remote"]');
      if (tab) tab.focus();
    }

    function actions(...nodes) {
      const row = el('div', 'rc-pa');
      row.append(...nodes);
      return row;
    }

    function place() {
      if (!popover || !anchor || !anchor.isConnected) return;
      const rect = anchor.getBoundingClientRect();
      const width = popover.offsetWidth || 340;
      popover.style.top = rect.bottom + 8 + 'px';
      popover.style.left =
        Math.max(8, Math.min(rect.right - width, env.innerWidth() - width - 8)) + 'px';
      if (env.setPopoverBottom)
        env.setPopoverBottom(
          Math.ceil(rect.bottom + 8 + (popover.offsetHeight || 0) + POPOVER_SHADOW),
        );
    }

    function paintPopover() {
      const vm = model();
      if (!popover || !vm) return;
      const active =
        doc.activeElement && popover.contains(doc.activeElement) ? doc.activeElement : null;
      const focused = active && (active.getAttribute('aria-label') || active.textContent);
      const list = popover.querySelector('.rc-away');
      const scrolled = list ? list.scrollTop : 0;
      const next = buildPopover(vm);
      popover.replaceWith(next);
      popover = next;
      const rebuilt = popover.querySelector('.rc-away');
      if (rebuilt && scrolled) rebuilt.scrollTop = scrolled;
      place();
      if (focused) {
        const again = [...popover.querySelectorAll('button')].find(
          (b) => (b.getAttribute('aria-label') || b.textContent) === focused,
        );
        if (again && !again.disabled) again.focus();
      }
    }

    function openPopover(b) {
      const vm = model();
      if (!vm) return;
      closePopover(false);
      message = null;
      firstRun = false;
      if (vm.live) loadAway().then(paintPopover);
      anchor = b;
      popover = buildPopover(vm);
      doc.body.append(popover);
      place();
      buttons.forEach((x) => paintButton(x, vm));
      popover.querySelector('.rc-switch').focus();
      refresh();
    }

    function closePopover(restoreFocus) {
      if (!popover) return;
      const was = anchor;
      firstRun = false;
      picking = false;
      pick = { ticked: null, showIdle: false };
      popover.remove();
      popover = null;
      anchor = null;
      if (env.setPopoverBottom) env.setPopoverBottom(0);
      buttons.forEach((x) => paintButton(x, model()));
      if (restoreFocus && was && was.isConnected) was.focus();
    }

    function paintBanner(vm) {
      const show =
        !suppressed() && vm && vm.banner && !dismissed.has(vm.banner.id) ? vm.banner : null;
      if (!show) {
        if (banner) {
          banner.remove();
          banner = null;
        }
        env.setBannerHeight(0);
        return;
      }
      const next = el('div', 'rc-banner');
      next.setAttribute('role', 'status');
      next.append(el('i', 'rc-sdot wait'), el('span', 'rc-banner-tx', show.text));
      if (show.actions.includes('restart'))
        next.append(button('Restart 12 hours', 'rc-btn-sm', restart));
      if (show.actions.includes('send'))
        next.append(button('Send anyway', 'rc-btn-sm', () => resolveHeld('send-anyway', vm)));
      if (show.actions.includes('drop'))
        next.append(button('Drop', 'rc-btn-sm', () => resolveHeld('cancel', vm)));
      const x = button('', 'rc-x', () => {
        dismissed.add(show.id);
        notifyDismissed();
        render();
      });
      x.setAttribute('aria-label', 'Dismiss');
      x.innerHTML =
        '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';
      next.append(x);
      if (banner) banner.replaceWith(next);
      else doc.body.append(next);
      banner = next;
      env.setBannerHeight(next.offsetHeight);
    }

    function render() {
      const vm = model();
      buttons.forEach((b) => {
        if (!b.isConnected && b !== anchor) buttons.delete(b);
        else paintButton(b, vm);
      });
      if (popover && (!vm || suppressed() || !anchor || !anchor.isConnected)) closePopover(false);
      else paintPopover();
      // Only the instance that is showing prunes and reports; a hidden one may hold an older status.
      if (vm && !suppressed()) {
        const before = dismissed.size;
        pruneDismissed(dismissed, vm);
        if (dismissed.size !== before) notifyDismissed();
      }
      paintBanner(vm);
      const tabEye = doc.querySelector('.smodal-tab[data-tab="remote"] .gator-eye');
      if (tabEye) tabEye.setAttribute('data-state', vm ? vm.eye : 'off');
    }

    doc.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && popover) {
        e.stopPropagation();
        if (firstRun) dismissFirstRun();
        else closePopover(true);
      }
    });
    doc.addEventListener('mousedown', (e) => {
      if (popover && !popover.contains(e.target) && !(anchor && anchor.contains(e.target)))
        closePopover(false);
    });
    env.onResize(() => {
      place();
      if (banner) env.setBannerHeight(banner.offsetHeight);
    });

    function start() {
      refresh();
      env.every(() => {
        if (!suppressed()) refresh();
      }, POLL_MS);
    }

    // A status somebody else fetched (the shell polls for the toolbar).
    function ingest(data) {
      take(data);
      render();
    }

    // Dismissals made in another window of the same app; they are not sent back.
    function setDismissed(ids) {
      dismissed.clear();
      (ids || []).forEach((id) => dismissed.add(id));
      render();
    }

    return {
      button: makeButton,
      refresh,
      render,
      start,
      ingest,
      setDismissed,
      close: () => closePopover(false),
      viewModel: model,
      _state: () => ({ status, popover, banner, message }),
    };
  }

  const api = { viewModel, create, minutesLeft, pruneDismissed, HINT };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else {
    root.remoteHeader = api;
    // The shell toolbar builds its own instance and feeds it from the shell.
    if (!root.gatorRemoteHeaderManual) {
      let toolbarEye = false;
      const shell = root.gatorShell;
      const instance = create({
        document,
        fetch: (url, init) => root.fetch(url, init),
        now: () => Date.now(),
        clock: (ms) => new Date(ms).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }),
        innerWidth: () => root.innerWidth,
        onResize: (fn) => root.addEventListener('resize', fn),
        every: (fn, ms) => setInterval(() => !document.hidden && fn(), ms),
        storage: (() => {
          try {
            return root.localStorage;
          } catch (_) {
            return null;
          }
        })(),
        openSettings: (tab) => root.openSettingsPanel && root.openSettingsPanel(tab),
        suppressed: () => toolbarEye,
        onDismissedChange: (ids) => shell && shell.remoteDismissed && shell.remoteDismissed(ids),
        setBannerHeight: (px) =>
          document.documentElement.style.setProperty('--rc-banner-h', px + 'px'),
      });
      root.remoteHeader.instance = instance;
      root.remoteHeader.button = instance.button;
      // One eye per window: while the shell toolbar shows it, the in-app eye and banner step aside.
      if (shell && shell.onToolbarEye) {
        const setEye = (on) => {
          const was = toolbarEye;
          toolbarEye = !!on;
          // Back in charge: fetch first, so a status that went stale while hidden never prunes dismissals.
          if (was && !toolbarEye) instance.refresh();
          else instance.render();
        };
        shell.onToolbarEye(setEye);
        shell.getToolbarEye().then(setEye, () => {});
        shell.onRemoteDismissed((ids) => instance.setDismissed(ids));
        shell.getRemoteDismissed().then(
          (ids) => instance.setDismissed(ids),
          () => {},
        );
      }
      if (document.readyState === 'loading')
        document.addEventListener('DOMContentLoaded', () => instance.start());
      else instance.start();
    }
  }
})(typeof window !== 'undefined' ? window : globalThis);
