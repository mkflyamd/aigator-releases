// Remote control in the header: a gator eye beside the address bar, its popover, and a window-level banner.
// The server owns the state; this file only shows it and sends the switch, the away list, Restart, Send anyway and Drop.
(function (root) {
  'use strict';

  const POLL_MS = 15000;
  const RECHECK_MS = 3000;
  const POPOVER_SHADOW = 16;
  const POPOVER_MARGIN = 12;
  const WINDOW_SECONDS = 12 * 3600;
  const HINT = ['In Teams or Slack, send ', '@gator/hi', ' to see commands.'];
  const FIRST_RUN_KEY = 'gator.remote-pill.sheet-seen';
  const FIRST_RUN_COPY =
    'Gator replies only in your own Teams and Slack chat. Everything else it would send stays a draft until you approve it.';
  const SETTINGS_LINK = 'Open Settings > Remote';
  const LIVE = ['on', 'warn_1h', 'warn_15m', 'connection_failed'];
  const TIPS = {
    off: 'Gator off duty',
    needs: 'Remote control: Needs attention. A session needs you.',
    fail: 'Remote control: Needs attention. A session could not be woken.',
    held: 'Remote control: Needs attention. A message is held.',
    offline: 'Remote control: Not connected',
    starting: 'Remote control: Connecting',
  };
  const HEADLINES = {
    on: ['ok', 'On'],
    low: ['wait', 'Turns off soon'],
    needs: ['wait', 'A session needs you'],
    fail: ['wait', 'A session could not be woken'],
    held: ['wait', 'A message is held'],
    offline: ['wait', 'Not connected'],
    starting: ['', 'Connecting…'],
  };
  const LINK_WORDS = {
    off: ['Off', ''],
    stopped: ['Stopped', 'wait'],
    checking: ['Connecting…', ''],
    ok: ['Connected', 'ok'],
    signed_out: ['Signed out', 'wait'],
    unreachable: ['Can’t reach', 'wait'],
  };
  const OFFLINE_LINE = 'Messages from chat are not reaching this computer.';
  const isDown = (c) => c.link === 'signed_out' || c.link === 'unreachable';
  const PICK_TITLE = 'Choose sessions';
  const PICK_INTRO = 'Remote control is off. Tick the sessions you can reach from Teams or Slack.';
  const NO_SESSIONS =
    'No sessions are open. Gator still answers in your chat. Open a session in AI Gator, or add one that is not running.';
  const PICK_FOOTER =
    'Lasts until you turn Remote off, or 12 hours. Keeps this computer awake while Remote control is on.';
  const IDLE_NEWEST = 20;
  const NOT_RUNNING_NOTE = 'Not running sessions resume when you turn on.';
  const SAVES_AS_YOU_TICK = 'Changes save as you tick.';
  const LOOKING = 'Looking for your sessions…';
  const LOOKING_IDLE = 'Looking for sessions that are not running…';
  const IDLE_FIRST = 8;
  const SEARCH_LABEL = 'Search sessions that are not running';
  const NEW_NOT_ADDED = 'New sessions aren’t added automatically.';
  const AWAY_WORDS = {
    open: ['ok', 'Open'],
    asleep: ['', 'Asleep, will wake'],
    ended: ['wait', 'Ended, restart from chat'],
    not_running: ['', 'Not running'],
  };
  const isRunning = (row) => row.state === 'open' || row.state === 'asleep';
  const sessionCount = (n) => n + (n === 1 ? ' session' : ' sessions');
  function agoLabel(seconds, nowMs) {
    const m = Math.floor((nowMs / 1000 - seconds) / 60);
    if (m < 1) return 'just now';
    if (m < 60) return m + 'm ago';
    if (m < 60 * 24) return Math.floor(m / 60) + 'h ago';
    const then = new Date(seconds * 1000);
    const now = new Date(nowMs);
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    if (then.toDateString() === yesterday.toDateString()) return 'yesterday';
    return then.toLocaleDateString([], { month: 'short', day: 'numeric' });
  }
  const CHANNEL_COPY = {
    teams: ['Teams', 'Your own chat'],
    slack: ['Slack', 'Your own DM'],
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
        return { blocked: false, reason: 'Ended after 12 h', body: null, action: null };
      case 'stopped_from_chat':
        return { blocked: false, reason: 'Stopped from chat', body: null, action: null };
      case 'off':
        return { blocked: false, reason: null, body: null, action: null };
      default:
        return { blocked: false, reason: reason || null, body: null, action: null };
    }
  }

  function waited(seconds) {
    return Math.max(1, Math.round(seconds / 60)) + ' min';
  }

  const channelName = (c) => (CHANNEL_COPY[c.name] || [c.name])[0];

  // The sentence under the headline, for the states where the chat link is the whole story.
  function linkLine(key, armed) {
    const down = armed.filter(isDown);
    if (key === 'on')
      return 'Nothing else to do. Send @gator/hi in ' + armed.map(channelName).join(' or ') + '.';
    if (key === 'offline')
      return (
        OFFLINE_LINE +
        (down.some((c) => c.link === 'signed_out')
          ? ' Sign in below and it reconnects on its own.'
          : ' Gator keeps trying.')
      );
    if (key === 'partial')
      return down
        .map((c) =>
          c.link === 'signed_out'
            ? channelName(c) + ' is signed out. It rejoins on its own once you sign in.'
            : 'Gator can’t reach ' + channelName(c) + '. It keeps trying.',
        )
        .join(' ');
    return null;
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
    const remaining =
      live && status.expires_at ? Math.max(0, status.expires_at - status.now - (elapsed || 0)) : 0;
    const low =
      status.state === 'warn_1h' ||
      status.state === 'warn_15m' ||
      (status.state === 'connection_failed' && remaining <= 3600);
    const armed = live ? (status.channels || []).filter((c) => c.armed) : [];
    // With replies blocked that is the headline; the rows still say what each link is.
    const links = replies ? [] : armed;
    const up = links.filter((c) => c.link === 'ok');
    const offline = links.length > 0 && links.every(isDown);
    const partial = !offline && up.length > 0 && links.some(isDown);
    const starting = links.length > 0 && !offline && !up.length;
    let key = 'off';
    if (live)
      key = held.length
        ? 'held'
        : offline
          ? 'offline'
          : failed.length
            ? 'fail'
            : needs.length
              ? 'needs'
              : low
                ? 'low'
                : partial
                  ? 'partial'
                  : starting
                    ? 'starting'
                    : 'on';
    const headline =
      key === 'partial' ? ['wait', 'On, ' + channelName(up[0]) + ' only'] : HEADLINES[key];
    const left = minutesLeft(remaining);
    const awake = live && status.keep_awake_held === true;
    // Waiting for the first answer from a chat is not a warning.
    const asleep = key === 'off' || key === 'starting';
    const vm = {
      key,
      live,
      eye: asleep ? 'off' : key === 'on' ? 'on' : 'warn',
      dot: asleep ? '' : key === 'on' && !replies ? 'ok' : 'warn',
      tip:
        (key === 'off'
          ? TIPS.off
          : key === 'on' && !replies
            ? 'Gator on watch' + (awake ? ' · Awake' : '')
            : key === 'on' || key === 'low'
              ? 'Remote control: ' +
                (key === 'on' && !replies ? 'On' : 'Needs attention') +
                ', ' +
                left +
                ' left'
              : key === 'partial'
                ? 'Remote control: ' + headline[1]
                : TIPS[key]) +
        (replies ? (key === 'on' || key === 'low' ? '. ' : ' ') + replies.tip : ''),
      replies,
      headline: replies && key === 'on' ? ['wait', replies.headline] : headline,
      line: live && !replies ? linkLine(key, armed) : null,
      left: left + ' left',
      pct: Math.min(100, Math.max(0, Math.round((remaining / WINDOW_SECONDS) * 100))),
      reason: status.reason || null,
      state: status.state,
      setup: live ? null : setupFor(status.state, status.reason, status.blocked_by),
      held: held[0] || null,
      failed: failed[0] || null,
      needs: needs[0] || null,
      channels: live
        ? (status.channels || []).map((c) => {
            const copy = CHANNEL_COPY[c.name] || [c.name, ''];
            const link = !c.enabled ? 'off' : !c.armed ? 'stopped' : c.link;
            const [text, dot] = LINK_WORDS[link];
            const row = { label: copy[0], sub: copy[1], text, dot };
            if (link === 'signed_out') row.signIn = true;
            return row;
          })
        : [],
      awake: awake
        ? { label: 'This computer', sub: 'Won’t sleep while on', text: 'Awake', dot: 'ok' }
        : null,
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
    } else if (offline) {
      vm.banner = { id: 'fail:offline', text: 'Remote control: ' + status.reason, actions: [] };
    } else if (vm.failed) {
      vm.banner = {
        id: 'fail:' + vm.failed.id,
        text:
          'Remote control: ' +
          vm.failed.name +
          ' could not be woken, so nothing sent to it arrives.',
        actions: [],
      };
    } else if (low) {
      vm.banner = {
        id: 'low',
        text: 'Remote control turns off in ' + left + '. Sessions stop when the time is up.',
        actions: ['restart'],
      };
    } else if (links.some(isDown)) {
      vm.banner = { id: 'fail:connection', text: 'Remote control: ' + status.reason, actions: [] };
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
    let shownLive = false;
    let away = null;
    let picking = false;
    let listOpen = false;
    let pick = freshPick();
    let idle = freshIdle();
    let awayLoad = null;
    let rechecking = false;
    const dismissed = new Set();

    function freshPick() {
      return { ticked: null, known: null, showIdle: false, loading: false, failed: false };
    }
    function freshIdle() {
      return {
        rows: null,
        loading: false,
        failed: false,
        shown: IDLE_FIRST,
        query: '',
        more: false,
      };
    }

    const nowSeconds = () => env.now() / 1000;
    const suppressed = () => !!(env.suppressed && env.suppressed());
    const notifyDismissed = () => env.onDismissedChange && env.onDismissedChange([...dismissed]);
    const model = () => viewModel(status, status ? nowSeconds() - fetchedAt : 0);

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
      render();
      recheck();
      const vm = model();
      if (popover && vm && vm.live) {
        await loadAway();
        paintPopover();
      }
    }

    // The first answer from a chat takes seconds; do not sit on "Connecting…" until the next poll.
    function recheck() {
      const vm = model();
      if (!env.after || rechecking || !vm || vm.key !== 'starting' || suppressed()) return;
      rechecking = true;
      env.after(() => {
        rechecking = false;
        refresh();
      }, RECHECK_MS);
    }

    // One request at a time: a poll that lands while the list is loading shares that request.
    function loadAway() {
      if (!awayLoad) {
        awayLoad = (async () => {
          try {
            const { ok, data } = await call('GET', '/api/remote/away');
            if (ok) {
              away = data;
              absorbRows();
            }
            return ok;
          } catch (_) {
            return false;
          } finally {
            awayLoad = null;
          }
        })();
      }
      return awayLoad;
    }

    // A session new to the picker is ticked when it asks first; one it has seen keeps the choice.
    function absorbRows() {
      if (!picking || !pick.ticked) return;
      (away.sessions || []).forEach((r) => {
        if (pick.known.has(r.session_id)) return;
        pick.known.add(r.session_id);
        if (r.preticked) pick.ticked.add(r.session_id);
      });
      tickRemembered(away.idle_remembered || []);
    }

    function tickRemembered(ids) {
      ids.forEach((id) => {
        if (pick.known.has(id)) return;
        pick.known.add(id);
        pick.ticked.add(id);
      });
    }

    async function fetchIdle() {
      const mine = idle;
      if (mine.loading) return;
      mine.loading = true;
      mine.failed = false;
      paintPopover();
      try {
        const { ok, data } = await call('GET', '/api/remote/away/idle');
        if (ok) {
          mine.rows = data.sessions || [];
          mine.more = !!data.more;
          if (picking && pick.ticked)
            tickRemembered(mine.rows.filter((r) => r.preticked).map((r) => r.session_id));
        } else mine.failed = true;
      } catch (_) {
        mine.failed = true;
      }
      mine.loading = false;
      if (mine === idle) paintPopover();
    }

    // Sessions on the list are shown above, not again under "not running".
    function pruneIdle() {
      if (!idle.rows || !away) return;
      const onList = new Set((away.sessions || []).map((r) => r.session_id));
      idle.rows = idle.rows.filter((r) => !onList.has(r.session_id));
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
      render();
      if (!message) refresh();
      return !message;
    }

    const turnOff = () => act('POST', '/api/remote/disarm');
    const restart = () => act('POST', '/api/remote/restart');

    // The picker opens at once with a "looking" row; the sessions fill in when the server answers.
    async function startPicker() {
      message = null;
      picking = true;
      listOpen = false;
      const mine = (pick = { ...freshPick(), ticked: new Set(), known: new Set(), loading: true });
      idle = freshIdle();
      paintPopover();
      const ok = await loadAway();
      if (pick !== mine) return;
      mine.loading = false;
      if (!ok) mine.failed = true;
      else if (!(away.sessions || []).some(isRunning) || (away.idle_remembered || []).length) {
        mine.showIdle = true;
        fetchIdle();
      }
      paintPopover();
      focusPicker();
    }

    // Focus waits on the popover while the list loads, and never lands on the Turn on button.
    function focusPicker() {
      if (!popover || doc.activeElement !== popover) return;
      const target = ['.rc-retry', '.rc-check', '.rc-cancel']
        .map((selector) => popover.querySelector(selector))
        .find(Boolean);
      if (target) target.focus();
    }

    function rememberFirstRun() {
      try {
        if (env.storage) env.storage.setItem(FIRST_RUN_KEY, '1');
      } catch (_) {
        /* the note just shows again next time */
      }
    }

    function togglePick(row) {
      if (!pick.ticked.delete(row.session_id)) pick.ticked.add(row.session_id);
      paintPopover();
    }

    function confirmPick() {
      if (pick.loading || busy) return undefined;
      const known = new Set([
        ...[...(away.sessions || []), ...(idle.rows || [])].map((r) => r.session_id),
        ...(away.idle_remembered || []),
      ]);
      const ids = [...pick.ticked].filter((id) => known.has(id));
      const lead = 'Could not turn on';
      const sent = act('POST', '/api/remote/away', { session_ids: ids }, lead, (data) => {
        away = data.away || null;
        pruneIdle();
        picking = false;
        pick = freshPick();
        rememberFirstRun();
      });
      paintPopover();
      return sent;
    }

    function toggleAway(row) {
      const ids = away.sessions.filter((r) => r.chosen).map((r) => r.session_id);
      const next = row.chosen
        ? ids.filter((id) => id !== row.session_id)
        : [...ids, row.session_id];
      row.chosen = !row.chosen;
      paintPopover();
      const lead = 'Could not change your list';
      const wasRunning = isRunning(row);
      act('POST', '/api/remote/away', { session_ids: next }, lead, (data) => {
        away = data.away || away;
        pruneIdle();
        if (row.chosen || wasRunning) return;
        idle.rows = null;
        if (pick.showIdle) fetchIdle();
      }).then((ok) => {
        if (ok) return;
        row.chosen = !row.chosen;
        loadAway().then(paintPopover);
      });
    }

    function awayRow(row, checked, hint, onToggle) {
      const li = el('li', 'rc-arow');
      const label = el('label', 'rc-alabel');
      const box = el('input', 'rc-check');
      box.type = 'checkbox';
      box.checked = checked;
      box.setAttribute('aria-label', row.name);
      box.addEventListener('click', () => onToggle(row));
      const info = el('span', 'rc-ainfo');
      const head = el('span', 'rc-aname');
      const nameText = el('b', '', row.name);
      nameText.title = row.name;
      head.append(nameText);
      if (row.new) head.append(el('i', 'rc-new', 'New'));
      const ago = row.last_active_at ? agoLabel(row.last_active_at, env.now()) : '';
      const project = ago ? row.project_id + ' · ' + ago : row.project_id;
      info.append(head, el('span', 'rc-aproj', project));
      const [dot, word] = AWAY_WORDS[row.state] || AWAY_WORDS.not_running;
      const state = el('span', 'rc-astat');
      state.append(el('i', 'rc-sdot ' + dot), word);
      if (hint && row.state === 'not_running') state.setAttribute('title', hint);
      label.append(box, info, state);
      li.append(label);
      if (row.warning) li.append(el('p', 'rc-awarn', row.warning));
      return li;
    }

    function awayList(rows, isChecked, hint, onToggle) {
      const list = el('ul', 'rc-away');
      rows.forEach((row) => list.append(awayRow(row, isChecked(row), hint, onToggle)));
      return list;
    }

    function skeleton(text) {
      const box = el('div', 'rc-skel');
      box.setAttribute('role', 'status');
      box.setAttribute('aria-busy', 'true');
      box.append(el('span', 'rc-skel-bar'), el('span', '', text));
      return box;
    }

    function idleLink(count, onClick) {
      const label = 'Add a session that is not running';
      const link = button(count == null ? label : label + ' (' + count + ')', 'rc-link', onClick);
      link.setAttribute('aria-expanded', String(pick.showIdle));
      return link;
    }

    function showIdleToggle() {
      pick.showIdle = !pick.showIdle;
      if (pick.showIdle && idle.rows === null && !idle.loading) fetchIdle();
      else paintPopover();
    }

    function searchBox(onInput) {
      const input = el('input', 'rc-search');
      input.type = 'text';
      input.value = idle.query;
      input.placeholder = 'Search by name';
      input.setAttribute('aria-label', SEARCH_LABEL);
      input.setAttribute('autocomplete', 'off');
      input.addEventListener('input', () => onInput(input.value));
      return input;
    }

    // Matches are all shown while searching, so there is no "Show more" then.
    function fillResults(box, rows, isChecked, hint, onToggle) {
      box.textContent = '';
      const query = idle.query.trim().toLowerCase();
      const hits = query ? rows.filter((r) => r.name.toLowerCase().includes(query)) : rows;
      if (!hits.length) {
        const text = idle.more
          ? 'No match in your ' + IDLE_NEWEST + ' newest sessions.'
          : 'No sessions match “' + idle.query.trim() + '”.';
        const none = el('p', 'rc-note', text);
        none.setAttribute('role', 'status');
        box.append(none);
        return;
      }
      const shown = query ? hits : hits.slice(0, idle.shown);
      box.append(awayList(shown, isChecked, hint, onToggle));
      if (hits.length > shown.length)
        box.append(
          button('Show ' + (hits.length - shown.length) + ' more', 'rc-link rc-more', () => {
            idle.shown = hits.length;
            paintPopover();
          }),
        );
    }

    // The link that opens the sessions that are not running, with the first rows under it.
    function idleSection(isChecked, hint, onToggle) {
      const rows = idle.rows;
      const count = rows ? rows.length : away && away.idle_count;
      const more = rows ? idle.more : !!(away && away.idle_more);
      const nodes = [];
      if (count === 0) return nodes;
      nodes.push(idleLink(more ? IDLE_NEWEST + '+' : count, showIdleToggle));
      if (!pick.showIdle) return nodes;
      if (rows) {
        const results = el('div', 'rc-iresults');
        const fill = () => fillResults(results, rows, isChecked, hint, onToggle);
        fill();
        nodes.push(
          searchBox((text) => {
            idle.query = text;
            fill();
            place();
          }),
          results,
        );
      } else if (idle.failed) {
        nodes.push(
          el('p', 'rc-note w', 'Could not look for sessions.'),
          button('Try again', 'rc-link', fetchIdle),
        );
      } else {
        nodes.push(skeleton(LOOKING_IDLE));
      }
      return nodes;
    }

    function pickerPanel(reason) {
      const panel = el('div', 'rc-pick');
      if (reason) panel.append(el('p', 'rc-note w', reason));
      panel.append(el('b', '', PICK_TITLE));
      const cancel = button('Cancel', 'rc-link rc-cancel', () => closePopover(true));
      if (pick.failed) {
        const again = el('p', 'rc-note', 'That did not work. ');
        again.append(button('Try again', 'rc-link rc-retry', startPicker));
        panel.append(el('p', 'rc-note w', 'Could not load your sessions'), again, actions(cancel));
        return panel;
      }
      const rows = (away && away.sessions) || [];
      const open = rows.filter(isRunning);
      const ticked = (r) => pick.ticked.has(r.session_id);
      const body = el('div', 'rc-pick-body');
      const runningIds = new Set(open.map((r) => r.session_id));
      const resumes = [...pick.ticked].filter((id) => !runningIds.has(id)).length;
      panel.append(el('p', 'rc-note', PICK_INTRO));
      if (!firstRunSeen()) panel.append(el('p', 'rc-note w', FIRST_RUN_COPY));
      panel.append(body);
      if (pick.loading) {
        body.append(skeleton(LOOKING));
      } else {
        if (open.length) body.append(awayList(open, ticked, NOT_RUNNING_NOTE, togglePick));
        else body.append(el('p', 'rc-note', NO_SESSIONS));
        body.append(...idleSection(ticked, NOT_RUNNING_NOTE, togglePick));
        if (pick.showIdle && idle.rows && idle.rows.length && !resumes)
          body.append(el('p', 'rc-note', NOT_RUNNING_NOTE));
      }
      const n = pick.ticked.size;
      let label = n ? 'Turn on with ' + sessionCount(n) : 'Turn on without sessions';
      if (busy) label = 'Turning on…';
      const confirm = button(label, 'rc-btn-sm pri', confirmPick);
      if (pick.loading || busy) {
        confirm.disabled = true;
        confirm.setAttribute('aria-disabled', 'true');
      }
      cancel.disabled = busy;
      if (resumes)
        panel.append(
          el('p', 'rc-note', 'Gator resumes ' + sessionCount(resumes) + ' when you turn on.'),
        );
      panel.append(actions(cancel, confirm), el('p', 'rc-note', PICK_FOOTER));
      return panel;
    }

    // Once on, the list is one row; the checkboxes show only while it is being changed.
    function listRow() {
      const n = (away.sessions || []).filter((r) => r.chosen).length;
      const text = (n ? sessionCount(n) : 'No sessions') + ' on your list';
      const link = button(listOpen ? 'Done' : n ? 'Change' : 'Add', 'rc-link', () => {
        listOpen = !listOpen;
        idle.query = '';
        paintPopover();
        const again = popover.querySelector('.rc-listrow .rc-link');
        if (again) again.focus();
      });
      link.setAttribute('aria-expanded', String(listOpen));
      const row = el('div', 'rc-listrow');
      row.append(el('span', '', text), link);
      return row;
    }

    function awayPanel() {
      const rows = away.sessions || [];
      const mine = rows.filter((r) => r.chosen);
      const others = rows.filter((r) => !r.chosen && isRunning(r));
      const panel = el('div', 'rc-awaybox');
      const checked = (r) => !!r.chosen;
      if (mine.length)
        panel.append(el('div', 'rc-pl', 'On your list'), awayList(mine, checked, null, toggleAway));
      if (others.length)
        panel.append(
          el('div', 'rc-pl', 'Not on your list'),
          awayList(others, checked, null, toggleAway),
        );
      panel.append(...idleSection(checked, null, toggleAway));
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
      pop.setAttribute('tabindex', '-1');
      shownLive = vm.live;
      const calm = vm.key === 'off' || vm.key === 'on' || vm.key === 'starting';
      if (!calm || vm.replies) pop.dataset.t = 'warn';
      if (vm.key === 'starting') pop.dataset.bar = 'quiet';
      if (vm.replies && vm.key === 'on') pop.dataset.bar = 'ok';
      const head = el('div', 'rc-ph');
      head.append(eyeIcon(vm.eye), el('b', '', 'Remote control'));
      // While off there is nothing to switch: the picker's button is the only way on.
      if (vm.live) {
        const sw = el('button', 'rc-switch');
        sw.type = 'button';
        sw.setAttribute('role', 'switch');
        sw.setAttribute('aria-checked', 'true');
        sw.setAttribute('aria-label', 'Remote control');
        sw.addEventListener('click', turnOff);
        head.append(sw);
      }
      pop.append(head);
      if (message) {
        if (message.lead) pop.append(el('p', 'rc-note w', message.lead));
        pop.append(messageText(message.text));
      }
      if (!vm.live) {
        const setup = vm.setup;
        if (!setup.blocked) {
          if (picking) pop.append(pickerPanel(setup.reason));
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
        if (vm.line) {
          pop.append(gatorText('p', vm.key === 'on' ? 'rc-note' : 'rc-note w', vm.line));
        }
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
              vm.needs.name +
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
              vm.failed.name +
                ' could not be woken, so nothing sent to it arrives. Restart it in AI Gator.',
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
        vm.channels.concat(vm.awake ? [vm.awake] : []).forEach((c) => {
          const li = el('li');
          const status = el('em');
          status.append(el('i', 'rc-sdot ' + c.dot), c.text);
          if (c.signIn) status.append(' · ', button('Sign in', 'rc-link', openSignIn));
          li.append(el('b', '', c.label), el('span', '', c.sub), status);
          list.append(li);
        });
        pop.append(list);
        if (away && away.confirmed) {
          pop.append(listRow());
          if (listOpen) pop.append(el('p', 'rc-note', SAVES_AS_YOU_TICK), awayPanel());
        }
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
      if (!vm.live && !(picking && pick.failed && !vm.setup.blocked)) {
        const hint = el('p', 'rc-hint');
        HINT.forEach((part, i) =>
          hint.append(i % 2 ? el('code', '', part) : doc.createTextNode(part)),
        );
        pop.append(hint);
      }
      return pop;
    }

    // The command is set as code wherever a sentence names it.
    function gatorText(tag, className, text) {
      const node = el(tag, className);
      text.split(/(@gator\/hi)/).forEach((part, i) => {
        if (part) node.append(i % 2 ? el('code', '', part) : doc.createTextNode(part));
      });
      return node;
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

    function openTab(name) {
      closePopover(false);
      if (env.openSettings) env.openSettings(name);
      const tab = doc.querySelector('.smodal-tab[data-tab="' + name + '"]');
      if (tab) tab.focus();
    }
    const openSettings = () => openTab('remote');
    // Settings > Apps is where Teams and Slack are signed in.
    const openSignIn = () => openTab('integrations');

    function actions(...nodes) {
      const row = el('div', 'rc-pa');
      row.append(...nodes);
      return row;
    }

    // Lists keep their own height cap only while the popover fits without its body scrolling.
    function capLists() {
      popover.classList.toggle('rc-capped', true);
      const body = popover.querySelector('.rc-pick-body');
      if (body && body.scrollHeight > body.clientHeight + 1)
        popover.classList.toggle('rc-capped', false);
    }

    function place() {
      if (!popover || !anchor || !anchor.isConnected) return;
      const rect = anchor.getBoundingClientRect();
      const width = popover.offsetWidth || 340;
      popover.style.top = rect.bottom + 8 + 'px';
      if (env.innerHeight)
        popover.style.maxHeight =
          Math.max(160, env.innerHeight() - rect.bottom - 8 - POPOVER_MARGIN) + 'px';
      popover.style.left =
        Math.max(8, Math.min(rect.right - width, env.innerWidth() - width - 8)) + 'px';
      capLists();
      if (env.setPopoverBottom)
        env.setPopoverBottom(
          Math.ceil(rect.bottom + 8 + (popover.offsetHeight || 0) + POPOVER_SHADOW),
        );
    }

    function paintPopover() {
      const vm = model();
      if (!popover || !vm) return;
      // Turned off, here or from chat: the popover closes rather than turning into the picker.
      if (shownLive && !vm.live) {
        closePopover(popover.contains(doc.activeElement));
        return;
      }
      const active =
        doc.activeElement && popover.contains(doc.activeElement) ? doc.activeElement : null;
      const focused =
        active && active !== popover && (active.getAttribute('aria-label') || active.textContent);
      const scrollers = '.rc-pick-body, .rc-away';
      const scrolled = [...popover.querySelectorAll(scrollers)].map((list) => list.scrollTop);
      const next = buildPopover(vm);
      popover.replaceWith(next);
      popover = next;
      next.querySelectorAll(scrollers).forEach((list, i) => {
        if (scrolled[i]) list.scrollTop = scrolled[i];
      });
      place();
      if (active) {
        const again = [...popover.querySelectorAll('button, input')].find(
          (b) => (b.getAttribute('aria-label') || b.textContent) === focused,
        );
        if (again && !again.disabled) again.focus();
        else popover.focus();
      }
    }

    function openPopover(b) {
      const vm = model();
      if (!vm) return;
      closePopover(false);
      message = null;
      listOpen = false;
      if (vm.live) loadAway().then(paintPopover);
      anchor = b;
      popover = buildPopover(vm);
      doc.body.append(popover);
      place();
      buttons.forEach((x) => paintButton(x, vm));
      const choosing = !vm.live && !vm.setup.blocked;
      ((!choosing && popover.querySelector('button')) || popover).focus();
      if (choosing) startPicker();
      refresh();
    }

    function closePopover(restoreFocus) {
      if (!popover) return;
      const was = anchor;
      picking = false;
      pick = freshPick();
      idle = freshIdle();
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
      // A block that lifts while the popover is open brings the picker.
      if (popover && vm && !vm.live && !vm.setup.blocked && !picking) startPicker();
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
        if (idle.query) {
          idle.query = '';
          paintPopover();
        } else closePopover(true);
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
      recheck();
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
      _place: place,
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
        innerHeight: () => root.innerHeight,
        onResize: (fn) => root.addEventListener('resize', fn),
        every: (fn, ms) => setInterval(() => !document.hidden && fn(), ms),
        after: (fn, ms) => setTimeout(fn, ms),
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
