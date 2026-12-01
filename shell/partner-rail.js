const {
  RAIL_WIDTH,
  PANE_WIDTH,
  railBounds,
  paneBounds,
  rectToBounds,
  sameBounds,
} = require('./partner-rail-geometry');
const { createPartnerPane } = require('./partner-pane');

const IDLE_MS = 500;
const ACTIVE_MS = 100;

function createPartnerRail({ electron, backendRequest, backendUrl, outlook, log = () => {} }) {
  const { BrowserWindow, dialog, screen } = electron;
  let timer = null;
  let running = false;
  let stopped = false;
  let csrf = null;
  let rail = null;
  let wanted = false;
  let lastBounds = null;
  let lastInset = 0;
  let lastError = '';
  const asked = new Set();

  const pane = createPartnerPane({
    BrowserWindow,
    backendUrl,
    outlook,
    log,
    onPin: (pin) =>
      post('/api/sdk/shell/handoff', {
        label: pin.label,
        url: outlook.url + 'inbox/id/' + encodeURIComponent(pin.id),
      }).catch((err) => log('partner rail pin handoff failed: ' + err.message)),
  });

  async function post(pathname, body) {
    if (!csrf) csrf = (await backendRequest('GET', '/api/csrf')).csrf_token;
    const res = await backendRequest('POST', pathname, {
      headers: { 'X-CSRF-Token': csrf },
      body: body === undefined ? {} : body,
    });
    if (res && typeof res.detail === 'string' && /CSRF/.test(res.detail)) {
      csrf = null;
      throw new Error(res.detail);
    }
    return res;
  }

  function sendInset(inset) {
    if (inset === lastInset) return;
    lastInset = inset;
    post('/api/sdk/shell/layout', { inset }).catch((err) =>
      log('partner rail layout failed: ' + err.message)
    );
  }

  function closeRail() {
    wanted = false;
    lastBounds = null;
    sendInset(0);
    pane.close();
    const win = rail;
    rail = null;
    if (win && !win.isDestroyed()) win.close();
  }

  function ensureRail() {
    if (rail && !rail.isDestroyed()) return rail;
    const origin = new URL(backendUrl).origin;
    lastBounds = null;
    rail = new BrowserWindow({
      width: RAIL_WIDTH,
      height: 600,
      show: false,
      frame: false,
      skipTaskbar: true,
      resizable: false,
      alwaysOnTop: true,
      webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
    });
    rail.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    rail.webContents.on('will-navigate', (event, url) => {
      if (new URL(url).origin !== origin) event.preventDefault();
    });
    rail.webContents.on('did-finish-load', pushActive);
    const win = rail;
    // Entries cached before the server sent no-cache stay fresh until they expire, so drop them.
    Promise.resolve(win.webContents.session.clearCache())
      .then(() => win.loadURL(`${backendUrl}/static/partner_rail.html`))
      .catch((err) => log('partner rail page failed to load: ' + err.message));
    return rail;
  }

  function pushActive() {
    if (!rail || rail.isDestroyed()) return;
    const script = `window.setActive && window.setActive(${JSON.stringify(pane.current())})`;
    Promise.resolve(rail.webContents.executeJavaScript(script)).catch(() => {});
  }

  function applyHost(host) {
    if (!wanted || !host) return;
    if (!host.alive) {
      closeRail();
      return;
    }
    const win = ensureRail();
    if (host.minimized || !host.rect) {
      if (win.isVisible()) win.hide();
      pane.hide();
      return;
    }
    const dip = screen.screenToDipRect(null, rectToBounds(host.rect));
    const workArea = screen.getDisplayMatching(dip).workArea;
    const paneWidth = pane.current() ? PANE_WIDTH : 0;
    const bounds = railBounds(dip, workArea, RAIL_WIDTH, paneWidth);
    if (!sameBounds(bounds, lastBounds)) {
      win.setBounds(bounds);
      lastBounds = bounds;
    }
    if (!win.isVisible()) win.showInactive();
    const stripX = bounds.x - paneWidth;
    if (paneWidth) pane.place(paneBounds(dip, workArea, paneWidth, RAIL_WIDTH));
    sendInset(Math.max(0, dip.x + dip.width - stripX));
  }

  async function askApproval(request) {
    const { response } = await dialog.showMessageBox({
      type: 'question',
      buttons: ['Allow', 'Deny'],
      defaultId: 1,
      cancelId: 1,
      title: 'Connect an app',
      message: `Allow ${request.origin} to connect?`,
      detail: `It calls itself "${request.host_name}". It will be able to open the rail, open apps beside it, and read and add pinned items.`,
    });
    await post('/api/sdk/shell/approve', { id: request.id, allow: response === 0 });
  }

  async function tick() {
    const polled = await post('/api/sdk/shell/poll');
    if (stopped) return;
    for (const request of polled.approvals || []) {
      if (asked.has(request.id)) continue;
      asked.add(request.id);
      askApproval(request).catch((err) => log('partner rail approval failed: ' + err.message));
    }
    for (const command of polled.commands || []) {
      if (command.type === 'rail.open') wanted = true;
      if (command.type === 'rail.close') closeRail();
      if (command.type === 'pane.open' && wanted) {
        pane.toggle(command.app_id);
        pushActive();
      }
    }
    applyHost(polled.host);
  }

  async function loop() {
    if (!running) return;
    try {
      await tick();
      lastError = '';
    } catch (err) {
      if (err.message !== lastError) log('partner rail poll failed: ' + err.message);
      lastError = err.message;
    }
    if (running) timer = setTimeout(loop, wanted ? ACTIVE_MS : IDLE_MS);
  }

  return {
    start() {
      if (running) return;
      running = true;
      loop();
    },
    stop() {
      stopped = true;
      running = false;
      clearTimeout(timer);
      closeRail();
    },
    tick,
  };
}

module.exports = { createPartnerRail };
