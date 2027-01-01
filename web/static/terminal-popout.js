// Standalone view of one coding-agent terminal session, opened in its own
// window by the shell's "Pop out" button. It attaches to the same PTY session
// as the main window over /api/terminal/agent, so both show the same agent.
(function () {
  const params = new URLSearchParams(location.search);
  const sessionId = params.get('session_id') || '';
  const label = params.get('label') || 'Terminal';
  document.title = label + ' - AI Gator';

  const statusEl = document.getElementById('status');

  // Same light/dark choice as the in-app terminals: the app theme, which the
  // page's inline script copies from localStorage into data-theme.
  const DARK = { background: '#0b0d12', foreground: '#d4d4d4', cursor: '#d4d4d4' };
  const LIGHT = { background: '#ffffff', foreground: '#0f172a', cursor: '#0f172a' };
  function xtermTheme() {
    return document.documentElement.getAttribute('data-theme') === 'light' ? LIGHT : DARK;
  }
  function applyTheme(theme) {
    term.options.theme = theme;
    document.body.style.background = theme.background;
  }

  const term = new Terminal({
    fontFamily: 'Consolas, "Courier New", monospace',
    fontSize: 13,
    cursorBlink: true,
    theme: xtermTheme(),
    scrollback: 5000,
    convertEol: false,
    linkHandler: window.gatorTermLinkHandler,
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(document.getElementById('term'));

  let ws = null;
  let seq = 0;
  let attempt = 0;
  let ended = false;
  let sentSize = null;

  function send(obj) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify(obj));
    return true;
  }

  // While a reconnect replays, the terminal holds the sizes the output was drawn at (see
  // tp-term-helpers.js); the pane's own size is kept here and comes back when the replay ends.
  let replayPane = null;

  function replaySize(cols, rows) {
    if (!Number.isInteger(cols) || !Number.isInteger(rows) || cols < 2 || rows < 1) return;
    if (!replayPane) replayPane = { cols: term.cols, rows: term.rows };
    term.write('', () => term.resize(cols, rows));
  }

  function replayEnd() {
    if (!replayPane) return;
    term.write('', () => {
      let size = null;
      try {
        size = fit.proposeDimensions();
      } catch {
        /* not visible yet */
      }
      if (!size || !(size.cols > 0) || !(size.rows > 0)) size = replayPane;
      replayPane = null;
      if (size.cols !== term.cols || size.rows !== term.rows) term.resize(size.cols, size.rows);
      refit();
    });
  }

  function refit() {
    if (replayPane) return;
    try {
      fit.fit();
    } catch {
      return;
    }
    const { cols, rows } = term;
    if (sentSize && sentSize.cols === cols && sentSize.rows === rows) return;
    if (send({ type: 'resize', cols, rows })) sentSize = { cols, rows };
  }

  function connect() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(
      proto +
        '//' +
        location.host +
        '/api/terminal/agent?session_id=' +
        encodeURIComponent(sessionId) +
        '&seq=' +
        seq,
    );
    ws.onopen = () => {
      statusEl.textContent = '';
      sentSize = null;
      replayPane = null;
      refit();
      term.focus();
    };
    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (msg.type === 'output') {
        if (typeof msg.seq === 'number') seq = msg.seq;
        attempt = 0;
        term.write(msg.data);
      } else if (msg.type === 'truncated') {
        term.reset();
        const { cols, rows } = term;
        send({ type: 'resize', cols: Math.max(cols - 1, 2), rows });
        send({ type: 'resize', cols, rows });
        sentSize = { cols, rows };
      } else if (msg.type === 'replay_size') {
        replaySize(msg.cols, msg.rows);
      } else if (msg.type === 'replay_end') {
        replayEnd();
      } else if (msg.type === 'exit') {
        ended = true;
        term.write('\r\n\x1b[33m[' + (msg.data || 'Session ended') + ']\x1b[0m\r\n');
        statusEl.textContent = 'Session ended';
      }
    };
    ws.onclose = () => {
      if (ended) return;
      attempt += 1;
      statusEl.textContent = 'Reconnecting...';
      setTimeout(connect, Math.min(1000 * attempt, 5000));
    };
  }

  applyTheme(xtermTheme());
  // The main window writes the effective theme to localStorage when it flips.
  window.addEventListener('storage', (e) => {
    if (e.key === 'gator-theme-effective') {
      document.documentElement.setAttribute(
        'data-theme',
        e.newValue === 'light' ? 'light' : 'dark',
      );
      applyTheme(xtermTheme());
    }
  });

  term.onData((data) => send({ type: 'input', data }));
  window.addEventListener('resize', refit);
  if (!sessionId) {
    statusEl.textContent = 'No session to show';
  } else {
    connect();
  }
})();
