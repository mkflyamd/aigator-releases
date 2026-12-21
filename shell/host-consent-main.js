// Electron wiring for MCP host consent: the key store over safeStorage, the main-process decision that signs a host
// approval, and the `mcp-host-consent` IPC handler.
//
// The renderer asks; it never decides. This module fetches the preview from the backend itself, shows a native dialog
// a page cannot draw or script, and only then signs the digest with the key. The backend stores a record only when the
// signature verifies, so nothing reachable from a page or an agent can mint consent. The parts that do not touch
// Electron (key format, signature, gate, dialog text) live in ./host-consent.js and are unit-tested.

'use strict';

const fs = require('fs');
const path = require('path');
const { app, safeStorage, dialog, ipcMain, BrowserWindow } = require('electron');

const hostConsent = require('./host-consent');

// A Linux launch without a real secret store must not write the key to disk.
function _storeUsable() {
  try {
    if (!safeStorage.isEncryptionAvailable()) return false;
    if (
      process.platform === 'linux' &&
      typeof safeStorage.getSelectedStorageBackend === 'function'
    ) {
      if (safeStorage.getSelectedStorageBackend() === 'basic_text') return false;
    }
    return true;
  } catch {
    return false;
  }
}

// The key store this process verifies against. Kept in its own folder under userData so it never mixes with other
// shell state.
function createConsentKeyStore() {
  return hostConsent.createKeyStore({
    dir: path.join(app.getPath('userData'), 'mcp-consent'),
    fs,
    encrypt: (text) => safeStorage.encryptString(text),
    decrypt: (blob) => safeStorage.decryptString(blob),
    usable: _storeUsable,
  });
}

// ── Backend calls the main process makes on the renderer's behalf ────────────────────────────────────────

function _backend({ gatorUrl, shellKey }) {
  function request(method, pathname, body, extraHeaders) {
    return new Promise((resolve, reject) => {
      const u = new URL(gatorUrl);
      const transport = require(u.protocol === 'https:' ? 'https' : 'http');
      const payload = body === undefined ? null : JSON.stringify(body);
      const headers = Object.assign({}, extraHeaders || {});
      // The shell key is this process's proof of identity for every call; the store route also needs a CSRF token
      // for the same Host, which post() fetches just before.
      if (shellKey) headers['X-AIGator-Shell-Key'] = shellKey;
      if (payload !== null) {
        headers['Content-Type'] = 'application/json';
        headers['Content-Length'] = Buffer.byteLength(payload);
      }
      const req = transport.request(
        { hostname: u.hostname, port: u.port, path: pathname, method, headers, timeout: 5000 },
        (res) => {
          let d = '';
          res.setEncoding('utf8');
          res.on('data', (c) => (d += c));
          res.on('end', () => {
            let parsed = null;
            try {
              parsed = d ? JSON.parse(d) : {};
            } catch {
              parsed = null;
            }
            resolve({ status: res.statusCode, data: parsed });
          });
        },
      );
      req.on('error', reject);
      req.on('timeout', () => req.destroy(new Error('request timed out')));
      if (payload !== null) req.write(payload);
      req.end();
    });
  }
  // A POST that also carries the CSRF token the store route requires (verify_csrf), on top of the shell key request()
  // always adds.
  async function post(pathname, body) {
    const csrf = await request('GET', '/api/csrf');
    const token = csrf.data && csrf.data.csrf_token;
    return request('POST', pathname, body, token ? { 'X-CSRF-Token': token } : {});
  }
  return { request, post };
}

// The native dialog for one connection, gated so only one can be open at a time and a burst is refused. Returns the
// store response on success, or { ok: false, cancelled/error } so the renderer can say why nothing changed.
async function _askAndStore({ conn, parent, deps }) {
  const { request, post } = deps;
  const preview = await request(
    'GET',
    `/api/config/mcp/${encodeURIComponent(conn.id)}/host-consent/preview`,
  );
  if (preview.status !== 200 || !preview.data) {
    return {
      ok: false,
      error: (preview.data && preview.data.detail) || 'Could not read this server.',
    };
  }
  const pv = preview.data;
  if (pv.problem || !pv.digest) {
    return { ok: false, error: pv.problem || 'This server cannot be approved right now.' };
  }
  if (!pv.asks) {
    return {
      ok: false,
      error:
        'AI Gator was started without its consent channel. Restart the app to approve this server.',
    };
  }

  const text = hostConsent.dialogText({
    name: pv.name,
    lines: pv.lines,
    catalog: pv.catalog,
    binary: pv.binary,
  });
  const { response } = await dialog.showMessageBox(parent, {
    type: 'warning',
    buttons: [text.approveLabel, 'Cancel'],
    defaultId: 1,
    cancelId: 1,
    noLink: true,
    title: text.title,
    message: text.message,
    detail: text.detail,
  });
  if (response !== 0) return { ok: false, cancelled: true };

  // Re-read under the store call on the backend side; the digest we signed is the one the dialog showed, and the
  // backend compares it to a freshly computed one before storing.
  const signature = hostConsent.signature(deps.consentKey, conn.id, pv.digest);
  const stored = await post(`/api/config/mcp/${encodeURIComponent(conn.id)}/host-consent`, {
    digest: pv.digest,
    signature,
  });
  if (stored.status !== 200 || !stored.data || stored.data.ok !== true) {
    return {
      ok: false,
      error: (stored.data && stored.data.detail) || 'Could not save the approval.',
    };
  }
  return { ok: true, digest: stored.data.digest };
}

// Register the `mcp-host-consent` handler. `origin` is the Gator page origin (GATOR_URL); a request from any other
// frame is refused, so a webview or a stray page cannot summon the dialog. One gate covers one-dialog-at-a-time and
// the rate limit across every connection.
function registerHostConsent({ gatorUrl, consentKey, shellKey, origin }) {
  const gate = hostConsent.createGate();
  let backend = null;
  function getBackend() {
    if (!backend) backend = _backend({ gatorUrl, consentKey, shellKey });
    return backend;
  }

  ipcMain.handle('mcp-host-consent', async (event, connectionId) => {
    const frame = event.senderFrame;
    if (!frame || !hostConsent.isGatorFrame(frame.url, origin))
      return { ok: false, error: 'Not from the AI Gator window.' };
    if (typeof connectionId !== 'string' || !connectionId)
      return { ok: false, error: 'No server given.' };

    const began = gate.begin();
    if (!began.ok) return { ok: false, error: began.error };
    try {
      const parent = BrowserWindow.fromWebContents(event.sender) || null;
      const b = getBackend();
      return await _askAndStore({
        conn: { id: connectionId },
        parent,
        deps: { request: b.request, post: b.post, consentKey },
      });
    } catch (err) {
      return { ok: false, error: (err && err.message) || 'Could not approve this server.' };
    } finally {
      gate.end();
    }
  });

  return gate;
}

module.exports = { createConsentKeyStore, registerHostConsent };
