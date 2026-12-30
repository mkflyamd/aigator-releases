// agent-startup-stream.js - a live "what is going on" card for an agent terminal that has
// painted but is not reading input yet. Claude Code, for one, shows its banner and then ignores
// stdin for several seconds; keys typed meanwhile are held by the PTY and appear all at once.
//
// The card floats over the pane and reserves no rows: a row-count change makes the agent repaint
// into its scrollback. Every line is a real event (spawn answered, socket open, first output,
// the agent's own startup handshake, first echo of typed input), never a guess.
//
// Loaded before tp-generic-agent-terminal.js, which calls in through window.agentStartup.

(function () {
  // A fast agent (a shell, Crush) is ready before this, so it never sees the card.
  const SHOW_AFTER_MS = 2500;
  const TICK_MS = 1000;
  const GIVE_UP_MS = 120000;
  const READY_LINGER_MS = 2500;
  const GIVE_UP_LINGER_MS = 8000;
  // No profile: the agent is ready once its output has been quiet this long.
  const SETTLE_MS = 1000;
  // A profile names the agent's own "startup is over" signal, for agents that go silent while
  // still starting, where quiet output would wrongly read as ready. Claude Code's last startup
  // step is an XTVERSION query (CSI > 0 q); its first echo follows 0.4-2.6 s later.
  const PROFILES = { claude: { probe: '\x1b[>0q', graceMs: 1000 } };

  function seconds(ms) {
    return (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + ' s';
  }

  function clearTimers(st) {
    clearTimeout(st.showTimer);
    clearInterval(st.tick);
    clearTimeout(st.giveUpTimer);
    clearTimeout(st.settleTimer);
    clearTimeout(st.readyTimer);
  }

  function remove(sess) {
    const st = sess && sess._startup;
    if (!st) return;
    clearTimeout(st.lingerTimer);
    st.state = 'gone';
    if (st.el) st.el.remove();
    st.el = null;
  }

  function render(sess) {
    const st = sess && sess._startup;
    if (!st || !st.shown || st.state === 'gone' || !sess.container) return;
    if (!st.el) {
      st.el = document.createElement('div');
      st.el.className = 'gtp-startup';
      st.el.setAttribute('role', 'status');
      st.el.setAttribute('aria-live', 'polite');
      sess.container.appendChild(st.el);
    }
    const now = st.endAt || Date.now();
    const nodes = [];

    const title = document.createElement('div');
    title.className = 'gtp-startup-title';
    const heading = document.createElement('span');
    heading.textContent =
      st.state === 'ready'
        ? st.name + ' ready in ' + seconds(now - st.t0)
        : st.state === 'timeout'
          ? st.name + ' is taking longer than usual'
          : 'Starting ' + st.name + ' - ' + seconds(now - st.t0);
    const dismiss = document.createElement('button');
    dismiss.className = 'gtp-startup-dismiss';
    dismiss.type = 'button';
    dismiss.setAttribute('aria-label', 'Dismiss startup status');
    dismiss.textContent = '×';
    dismiss.addEventListener('click', () => end(sess));
    title.append(heading, dismiss);
    nodes.push(title);

    st.lines.forEach((line, i) => {
      const row = document.createElement('div');
      const active = st.state === 'starting' && i === st.lines.length - 1;
      row.className = 'gtp-startup-line' + (active ? ' gtp-startup-line--active' : '');
      row.textContent = line.text + (active ? ' ' + seconds(now - line.at) : '');
      nodes.push(row);
    });

    if (st.queuedNote && st.state === 'starting') {
      const note = document.createElement('div');
      note.className = 'gtp-startup-note';
      note.textContent =
        'What you type now is held, and shows up all at once when ' + st.name + ' is ready.';
      nodes.push(note);
    }
    st.el.replaceChildren(...nodes);
  }

  function push(sess, text) {
    const st = sess._startup;
    st.lines.push({ text, at: Date.now() });
    render(sess);
  }

  function finish(sess, how) {
    const st = sess && sess._startup;
    if (!st || st.state !== 'starting') return;
    clearTimers(st);
    st.endAt = Date.now();
    if (how === 'ready' || how === 'timeout') {
      st.state = how;
      if (how === 'ready') st.lines.push({ text: 'Ready for input', at: st.endAt });
      if (st.shown) {
        render(sess);
        st.lingerTimer = setTimeout(
          () => remove(sess),
          how === 'ready' ? READY_LINGER_MS : GIVE_UP_LINGER_MS,
        );
        return;
      }
    }
    remove(sess);
  }

  // Called when a session is created, before its PTY is spawned.
  function begin(sess, name) {
    if (!sess) return;
    end(sess);
    const st = {
      name,
      t0: Date.now(),
      state: 'starting',
      shown: false,
      lines: [],
      marks: {},
      tail: '',
      inputAt: 0,
      probeAt: 0,
      running: false,
      queuedNote: false,
      el: null,
    };
    sess._startup = st;
    st.showTimer = setTimeout(() => {
      st.shown = true;
      render(sess);
    }, SHOW_AFTER_MS);
    st.tick = setInterval(() => render(sess), TICK_MS);
    st.giveUpTimer = setTimeout(() => finish(sess, 'timeout'), GIVE_UP_MS);
    push(sess, 'Starting ' + name);
  }

  // Adds a line once per key; the previous line is then done.
  function mark(sess, key, text) {
    const st = sess && sess._startup;
    if (!st || st.state !== 'starting' || st.marks[key]) return;
    st.marks[key] = true;
    push(sess, text);
  }

  function noteOutput(sess, data, visible) {
    const st = sess && sess._startup;
    if (!st || st.state !== 'starting') return;
    if (visible && !st.running) {
      st.running = true;
      push(sess, st.name + ' is running, finishing startup');
    }
    const profile = PROFILES[sess.agent];
    if (profile) {
      const hay = st.tail + String(data || '');
      st.tail = hay.slice(-(profile.probe.length - 1));
      if (!st.probeAt && hay.includes(profile.probe)) {
        st.probeAt = Date.now();
        push(sess, st.name + ' finished its startup handshake');
        st.readyTimer = setTimeout(() => finish(sess, 'ready'), profile.graceMs);
      }
    } else if (visible) {
      clearTimeout(st.settleTimer);
      st.settleTimer = setTimeout(() => finish(sess, 'ready'), SETTLE_MS);
    }
    // Output after the user typed is the agent echoing: it is reading input.
    if (visible && st.inputAt && Date.now() >= st.inputAt) finish(sess, 'ready');
  }

  // Typing only: the terminal's own replies (device attributes, focus reports) start with ESC.
  function noteInput(sess, data) {
    const st = sess && sess._startup;
    if (!st || st.state !== 'starting' || !data || data.charCodeAt(0) === 0x1b) return;
    st.inputAt = Date.now();
    if (!st.queuedNote) {
      st.queuedNote = true;
      render(sess);
    }
  }

  function end(sess) {
    const st = sess && sess._startup;
    if (!st) return;
    if (st.state === 'starting') {
      clearTimers(st);
    }
    remove(sess);
  }

  window.agentStartup = { begin, mark, noteOutput, noteInput, end };
})();
