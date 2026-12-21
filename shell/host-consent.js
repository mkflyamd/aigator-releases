// Host consent for MCP servers that must run outside the sandbox (spec section 7).
//
// The Electron main process owns the decision: it fetches the preview from the backend itself, shows a native
// dialog a page cannot click or script, and signs the host-approval digest with a key only this process holds.
// The backend route can only store a record that carries a valid signature, so nothing the renderer or an agent
// can reach can mint consent.
//
// This file holds the parts that do not need Electron, so they can be tested with `node --test`: the key store
// (with an injectable encrypt/decrypt), the signature, the dialog-text cut, and the digest comparison. main.js
// wires the real safeStorage, dialog and IPC.

'use strict';

const crypto = require('crypto');

const KEY_BYTES = 32;
const KEY_FILE = 'mcp-host-consent-key.bin';
// One dialog at a time; a burst of requests is refused rather than queued.
const RATE_LIMIT = 6;
const RATE_WINDOW_MS = 60 * 1000;
const MAX_TEXT = 4000;

// Control characters (C0, DEL, C1), zero-width marks and the bidirectional embedding/override/isolate characters.
// A server controls the text the user reads, so it must not be able to hide or reorder it.
// U+0000-U+001F, U+007F-U+009F, U+200B-U+200F, U+202A-U+202E, U+2060-U+2064, U+2066-U+2069, U+FEFF.
const _STRIP = new RegExp(
  '[' +
    '\u0000-\u001f' +
    '\u007f-\u009f' +
    '\u200b-\u200f' +
    '\u202a-\u202e' +
    '\u2060-\u2064' +
    '\u2066-\u2069' +
    '\ufeff' +
    ']',
  'g',
);

function cleanText(value, max) {
  const s = String(value == null ? '' : value).replace(_STRIP, '');
  const limit = max || MAX_TEXT;
  return s.length > limit ? s.slice(0, limit) + '...' : s;
}

// Must match web/mcp/consent.py::_signature byte for byte: the signing domain, the connection id and the digest are
// joined with a NUL (0x00) separator (spec section 7). If the two ever disagree, every signature the shell produces
// is refused by the backend.
const SIGNING_DOMAIN = 'aigator-mcp-host-consent-v1';
const SEP = '\x00';

function signature(consentKey, connectionId, digest) {
  const message = `${SIGNING_DOMAIN}${SEP}${connectionId}${SEP}${digest}`;
  return (
    'sha256:' +
    crypto
      .createHmac('sha256', Buffer.from(consentKey, 'utf8'))
      .update(message, 'utf8')
      .digest('hex')
  );
}

function sameDigest(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  const ba = Buffer.from(a, 'utf8');
  const bb = Buffer.from(b, 'utf8');
  return ba.length === bb.length && crypto.timingSafeEqual(ba, bb);
}

// -- Key store ------------------------------------------------------------------------------------------

// encrypt/decrypt are safeStorage.encryptString / decryptString. `usable()` says whether the OS store can protect
// the key (safeStorage.isEncryptionAvailable and, on Linux, not the basic_text backend). When it cannot, the key
// lives only for this launch and nothing is written to disk.
function createKeyStore({ dir, fs, encrypt, decrypt, usable }) {
  let cached = null;

  function fromDisk() {
    try {
      const blob = fs.readFileSync(require('path').join(dir, KEY_FILE));
      const text = decrypt(blob);
      return text && text.length >= KEY_BYTES ? text : null;
    } catch {
      return null;
    }
  }

  return {
    // The key this process verifies against. Generated once and persisted encrypted when the OS store works.
    get() {
      if (cached) return cached;
      if (usable && usable()) {
        const stored = fromDisk();
        if (stored) {
          cached = stored;
          return cached;
        }
        cached = crypto.randomBytes(KEY_BYTES).toString('hex');
        try {
          fs.mkdirSync(dir, { recursive: true });
          const tmp = require('path').join(dir, KEY_FILE + '.new');
          fs.writeFileSync(tmp, encrypt(cached), { mode: 0o600 });
          fs.renameSync(tmp, require('path').join(dir, KEY_FILE));
        } catch {
          // keep it in memory; the next launch asks again
        }
        return cached;
      }
      cached = crypto.randomBytes(KEY_BYTES).toString('hex');
      return cached;
    },
  };
}

// -- Request gate ---------------------------------------------------------------------------------------

// Accepts one dialog at a time and at most RATE_LIMIT requests per RATE_WINDOW_MS. `now` is injectable for tests.
function createGate({ limit, windowMs, now } = {}) {
  const max = limit || RATE_LIMIT;
  const span = windowMs || RATE_WINDOW_MS;
  const clock = now || Date.now;
  const recent = [];
  let open = false;
  return {
    begin() {
      if (open) return { ok: false, error: 'A consent dialog is already open.' };
      const t = clock();
      while (recent.length && t - recent[0] > span) recent.shift();
      if (recent.length >= max)
        return { ok: false, error: 'Too many requests. Wait a minute and try again.' };
      recent.push(t);
      open = true;
      return { ok: true };
    },
    end() {
      open = false;
    },
    isOpen() {
      return open;
    },
  };
}

// The dialog's body: the backend's preview lines, cleaned and cut, plus the one wording rule (catalog vs
// unreviewed). Returns { title, message, detail, approveLabel } for dialog.showMessageBox.
function dialogText(preview) {
  const name = cleanText(preview && preview.name, 120) || 'This server';
  const lines = Array.isArray(preview && preview.lines) ? preview.lines : [];
  const body = lines.map((l) => cleanText(l, 400)).join('\n');
  const catalog = cleanText(preview && preview.catalog, 120);
  const wording = catalog || 'unreviewed';
  const detail = [body, '', `Source: ${wording}`, '', cleanText(preview && preview.binary, 500)]
    .filter((s) => s !== '')
    .join('\n');
  return {
    title: 'Allow this MCP server to run on this computer?',
    message: `${name} will run outside the sandbox, with your full user access. Only allow this if you trust where it came from.`,
    detail: detail.slice(0, MAX_TEXT),
    approveLabel: 'Allow',
  };
}

// Electron reports the sender frame's full URL (path included) while the window is loaded from the backend origin, so
// the check compares origins, never whole URLs. Anything that does not parse is not the AI Gator window.
function isGatorFrame(frameUrl, origin) {
  try {
    if (!frameUrl || !origin) return false;
    return new URL(frameUrl).origin === new URL(origin).origin;
  } catch (_) {
    return false;
  }
}

module.exports = {
  isGatorFrame,
  MAX_TEXT,
  RATE_LIMIT,
  RATE_WINDOW_MS,
  SIGNING_DOMAIN,
  cleanText,
  signature,
  sameDigest,
  createKeyStore,
  createGate,
  dialogText,
};
