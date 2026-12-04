const PANES = {
  context: { page: '/static/partner_context.html' },
  outlook: {},
};

const PIN_POLL_MS = 300;
const TAKE_PIN =
  '(function(){var c=window.__gatorPinCtx||null;window.__gatorPinCtx=null;return c;})()';

function hostOf(url) {
  try {
    return new URL(url).hostname;
  } catch {
    return '';
  }
}

function createPartnerPane({ BrowserWindow, backendUrl, outlook, onPin = () => {}, log = () => {} }) {
  const origin = new URL(backendUrl).origin;
  const onHomeHost = (url) => (outlook.homeHosts || []).includes(hostOf(url));
  let win = null;
  let appId = null;

  function build(id) {
    const common = { width: 420, height: 600, show: false, frame: false, skipTaskbar: true, resizable: false, alwaysOnTop: true };
    if (id === 'outlook') {
      const w = new BrowserWindow({
        ...common,
        webPreferences: { session: outlook.session(), contextIsolation: true, nodeIntegration: false },
      });
      outlook.applyPolicy(w);
      w.webContents.on('dom-ready', () => {
        Promise.resolve(w.webContents.executeJavaScript(outlook.pinModule)).catch((err) =>
          log('partner outlook pin button failed: ' + err.message),
        );
      });
      // A pin made in the pane leaves the page as window.__gatorPinCtx; take it and hand it on.
      const timer = setInterval(() => {
        if (w.isDestroyed()) return clearInterval(timer);
        if (!onHomeHost(w.webContents.getURL())) return;
        Promise.resolve(w.webContents.executeJavaScript(TAKE_PIN))
          .then((ctx) => {
            if (ctx && ctx.id) onPin({ id: String(ctx.id), label: String(ctx.label || 'Email') });
          })
          .catch(() => {});
      }, PIN_POLL_MS);
      timer.unref();
      w.on('closed', () => clearInterval(timer));
      Promise.resolve(w.webContents.loadURL(outlook.url)).catch((err) =>
        log('partner outlook pane failed to load: ' + err.message),
      );
      return w;
    }
    const w = new BrowserWindow({
      ...common,
      webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
    });
    w.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    w.webContents.on('will-navigate', (event, url) => {
      if (new URL(url).origin !== origin) event.preventDefault();
    });
    Promise.resolve(w.loadURL(backendUrl + PANES[id].page)).catch((err) =>
      log('partner pane failed to load: ' + err.message),
    );
    return w;
  }

  function close() {
    const old = win;
    win = null;
    appId = null;
    if (old && !old.isDestroyed()) old.close();
  }

  function current() {
    if (win && win.isDestroyed()) {
      win = null;
      appId = null;
    }
    return appId;
  }

  // Opens the app's pane, or closes it when it is already the open one.
  function toggle(id) {
    if (!PANES[id]) return current();
    if (current() === id) {
      close();
      return null;
    }
    close();
    win = build(id);
    appId = id;
    return id;
  }

  function place(bounds) {
    if (!current()) return;
    win.setBounds(bounds);
    if (!win.isVisible()) win.showInactive();
  }

  function hide() {
    if (current() && win.isVisible()) win.hide();
  }

  return { toggle, close, current, place, hide };
}

module.exports = { createPartnerPane };
