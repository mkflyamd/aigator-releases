// The parts of MCP host consent that do not touch Electron: the signature the shell produces (which the backend must
// accept byte for byte), the key store over an injectable stand-in for safeStorage, the one-dialog gate, the cleaned
// dialog text, and the digest comparison. main.js wires the real safeStorage, dialog and IPC.

const assert = require('assert');
const path = require('path');
const test = require('node:test');
const {
  signature,
  sameDigest,
  createKeyStore,
  createGate,
  dialogText,
  cleanText,
  SIGNING_DOMAIN,
  RATE_LIMIT,
  MAX_TEXT,
} = require('../shell/host-consent');

// A known-answer vector shared with the Python side (web/mcp/consent.py). The message is domain + 0x00 + connection
// id + 0x00 + digest. If either side ever changes the separators or the domain, this test and the Python one fail.
const KEY = 'test-consent-key';
const CID = 'conn-123';
const DIGEST = 'abc123def456'; // pragma: allowlist secret
const KAT = 'sha256:0d4dfda902507027e6a8bdbfe6d6bfbf59b138870159889ae64f32f072b3e8ef'; // pragma: allowlist secret
// The value the backend would produce if the NUL separators were dropped — the bug this vector guards against.
const NO_SEPARATOR = 'sha256:982d7d3f87bf1c14d9218dc39cbb0c5962fe71d15c9664a172b2b18ca2e95772';

test('the signature matches the backend vector byte for byte', () => {
  assert.strictEqual(SIGNING_DOMAIN, 'aigator-mcp-host-consent-v1');
  assert.strictEqual(signature(KEY, CID, DIGEST), KAT);
});

test('the signature is not the separator-less form the backend once used', () => {
  assert.notStrictEqual(signature(KEY, CID, DIGEST), NO_SEPARATOR);
});

test('connection id and digest cannot be re-split across the separator', () => {
  // Without the NUL separator, ("ab","c") and ("a","bc") would collide. With it, they differ.
  assert.notStrictEqual(signature(KEY, 'ab', 'c'), signature(KEY, 'a', 'bc'));
});

test('sameDigest compares equal strings and nothing else', () => {
  assert.strictEqual(sameDigest('abc', 'abc'), true);
  assert.strictEqual(sameDigest('abc', 'abd'), false);
  assert.strictEqual(sameDigest('abc', 'abcd'), false);
  assert.strictEqual(sameDigest(null, 'abc'), false);
  assert.strictEqual(sameDigest('abc', 123), false);
});

// ── Key store ─────────────────────────────────────────────────────────────────────────────────────────

function fakeFs() {
  const files = new Map();
  return {
    files,
    readFileSync: (p) => {
      if (!files.has(p)) throw new Error('ENOENT ' + p);
      return files.get(p);
    },
    mkdirSync: () => {},
    writeFileSync: (p, data) => files.set(p, data),
    renameSync: (a, b) => {
      files.set(b, files.get(a));
      files.delete(a);
    },
  };
}

const fakeEncrypt = (text) => Buffer.from('enc:' + text, 'utf8');
const fakeDecrypt = (blob) => String(blob).replace(/^enc:/, '');

test('the key is generated once, persisted encrypted, and reused on the next launch', () => {
  const fs = fakeFs();
  const opts = {
    dir: '/ud/mcp-consent',
    fs,
    encrypt: fakeEncrypt,
    decrypt: fakeDecrypt,
    usable: () => true,
  };
  const first = createKeyStore(opts).get();
  assert.strictEqual(first.length, 64); // 32 random bytes, hex
  // A fresh store over the same disk reads the same key back.
  const second = createKeyStore(opts).get();
  assert.strictEqual(second, first);
  // It is stored encrypted, never as the raw key.
  const stored = fs.readFileSync(path.join('/ud/mcp-consent', 'mcp-host-consent-key.bin'));
  assert.strictEqual(String(stored), 'enc:' + first);
});

test('with no usable OS store the key lives only for this launch', () => {
  const fs = fakeFs();
  const store = createKeyStore({
    dir: '/ud/mcp-consent',
    fs,
    encrypt: fakeEncrypt,
    decrypt: fakeDecrypt,
    usable: () => false,
  });
  const key = store.get();
  assert.strictEqual(key.length, 64);
  assert.strictEqual(fs.files.size, 0); // nothing written to disk
  // A brand new store over the same (empty) disk gets a different key.
  const other = createKeyStore({
    dir: '/ud/mcp-consent',
    fs,
    encrypt: fakeEncrypt,
    decrypt: fakeDecrypt,
    usable: () => false,
  }).get();
  assert.notStrictEqual(other, key);
});

// ── Gate ─────────────────────────────────────────────────────────────────────────────────────────────

test('the gate admits one dialog at a time and refuses a burst', () => {
  let now = 1000;
  const gate = createGate({ limit: 3, windowMs: 60000, now: () => now });
  assert.strictEqual(gate.begin().ok, true);
  assert.strictEqual(gate.begin().ok, false); // already open
  gate.end();
  assert.strictEqual(gate.begin().ok, true);
  gate.end();
  assert.strictEqual(gate.begin().ok, true);
  gate.end();
  // Fourth within the window is refused, even though none is open.
  const refused = gate.begin();
  assert.strictEqual(refused.ok, false);
  assert.match(refused.error, /wait a minute/i);
  // After the window it resets.
  now += 60001;
  assert.strictEqual(gate.begin().ok, true);
});

test('the default gate rate limit is the documented one', () => {
  assert.strictEqual(RATE_LIMIT, 6);
});

// ── Dialog text ──────────────────────────────────────────────────────────────────────────────────────

test('dialog text cuts control and bidi characters and names the source', () => {
  const out = dialogText({
    name: 'Play\x1bwright\u202egator',
    lines: ['runs on this computer', 'reads C:\\x\u200b'],
    catalog: 'First-party',
    binary: 'C:\\bin\\node.exe',
  });
  assert.ok(!/[\u001b\u202e\u200b]/.test(out.message + out.detail));
  assert.match(out.message, /Playwrightgator/);
  assert.match(out.detail, /Source: First-party/);
  assert.match(out.detail, /C:\\bin\\node\.exe/);
  assert.strictEqual(out.approveLabel, 'Allow');
});

test('an unreviewed server is labelled unreviewed and long text is cut', () => {
  const out = dialogText({ name: 'X', lines: ['y'], catalog: '', binary: 'z' });
  assert.match(out.detail, /Source: unreviewed/);
  assert.ok(out.detail.length <= MAX_TEXT);
  assert.strictEqual(cleanText('a'.repeat(MAX_TEXT + 10)).endsWith('...'), true);
});

// Electron reports the sender frame's full URL (with a path); the window is loaded from the backend origin.
test('isGatorFrame accepts the app page at any path on the backend origin', () => {
  const { isGatorFrame } = require('../shell/host-consent');
  assert.strictEqual(isGatorFrame('http://127.0.0.1:8002/', 'http://127.0.0.1:8002'), true);
  assert.strictEqual(
    isGatorFrame('http://127.0.0.1:8002/index.html?x=1#y', 'http://127.0.0.1:8002'),
    true,
  );
  assert.strictEqual(isGatorFrame('http://127.0.0.1:8002', 'http://127.0.0.1:8002/'), true);
});

test('isGatorFrame refuses any other origin, a missing frame and unparseable input', () => {
  const { isGatorFrame } = require('../shell/host-consent');
  const origin = 'http://127.0.0.1:8002';
  assert.strictEqual(isGatorFrame('http://127.0.0.1:8003/', origin), false);
  assert.strictEqual(isGatorFrame('http://127.0.0.1:8002.evil.test/', origin), false);
  assert.strictEqual(isGatorFrame('https://127.0.0.1:8002/', origin), false);
  assert.strictEqual(isGatorFrame('http://localhost:8002/', origin), false);
  assert.strictEqual(isGatorFrame('', origin), false);
  assert.strictEqual(isGatorFrame(undefined, origin), false);
  assert.strictEqual(isGatorFrame('not a url', origin), false);
  assert.strictEqual(isGatorFrame('http://127.0.0.1:8002/', ''), false);
});
