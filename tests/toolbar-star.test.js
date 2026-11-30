const test = require('node:test');
const assert = require('node:assert');
const star = require('../shell/toolbar-star');

const apps = [
  { id: 'custom-power-bi', url: 'https://app.powerbi.com/home' },
  { id: 'custom-cnn', url: 'https://www.cnn.com/' },
];

test('originKey lower-cases and rejects non-http', () => {
  assert.strictEqual(star.originKey('HTTPS://App.PowerBI.com/x?y=1'), 'https://app.powerbi.com');
  assert.strictEqual(star.originKey('about:blank'), '');
  assert.strictEqual(star.originKey('not a url'), '');
});

test('findStarredApp matches by origin, ignoring path', () => {
  assert.strictEqual(
    star.findStarredApp('https://app.powerbi.com/groups/1/reports/2', apps, new Set()),
    'custom-power-bi',
  );
  assert.strictEqual(star.findStarredApp('https://edition.cnn.com/', apps, new Set()), null);
});

test('findStarredApp skips apps pending deletion', () => {
  assert.strictEqual(
    star.findStarredApp('https://www.cnn.com/world', apps, new Set(['custom-cnn'])),
    null,
  );
});

test('starState reports filled with the app id, else empty', () => {
  assert.deepStrictEqual(star.starState('https://www.cnn.com/a', apps, new Set()), {
    state: 'filled',
    appId: 'custom-cnn',
  });
  assert.deepStrictEqual(star.starState('https://example.com/', apps, new Set()), {
    state: 'empty',
    appId: null,
  });
});

test('defaultAppName prefers the title, falls back to the host, caps length', () => {
  assert.strictEqual(star.defaultAppName('  Sales Dashboard ', 'https://x.com'), 'Sales Dashboard');
  assert.strictEqual(star.defaultAppName('', 'https://www.example.com/a'), 'example.com');
  assert.strictEqual(star.defaultAppName('a'.repeat(60), 'https://x.com').length, 40);
});

test('clicking a filled star removes straight away only when no pins would be lost', () => {
  const html = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'shell', 'toolbar.html'),
    'utf8',
  );
  const click = html.match(/elStar\.addEventListener\('click'[\s\S]*?\n        \}\);/)[0];
  assert(/star\.state === 'filled'[\s\S]*onFilledStarClick\(\)/.test(click));
  assert(!/toolbar:star-remove/.test(click));
  const gate = html.match(/async function onFilledStarClick\(\) \{[\s\S]*?\n        \}\n/)[0];
  assert(/info && info\.count === 0\) \{[\s\S]*toolbar:star-remove/.test(gate));
  assert(/else if \(!bubbleOpen\(\)\) \{\s*openBubble\(info && info\.note\)/.test(gate));
});

test('the main process relays the toast Rename action to the toolbar bubble', () => {
  const read = (...p) =>
    require('node:fs').readFileSync(require('node:path').join(__dirname, '..', ...p), 'utf8');
  assert(/ipcMain\.on\('custom-app:open-rename'/.test(read('shell', 'main.js')));
  assert(/'toolbar:open-bubble'/.test(read('shell', 'main.js')));
  assert(/ipcRenderer\.on\('toolbar:open-bubble'/.test(read('shell', 'toolbar.html')));
  assert(/customAppOpenRename/.test(read('shell', 'preload.js')));
});

test('removalNote states the real pin count and never claims pins that do not exist', () => {
  assert.strictEqual(
    star.removalNote(3),
    'Removing deletes its 3 pins, settings and saved sign-in.',
  );
  assert.strictEqual(
    star.removalNote(1),
    'Removing deletes its 1 pin, settings and saved sign-in.',
  );
  assert.strictEqual(
    star.removalNote(0),
    "Removing deletes this app's settings and saved sign-in.",
  );
  for (const unknown of [null, undefined, -1, 1.5, '2', NaN]) {
    assert.strictEqual(
      star.removalNote(unknown),
      'Removing deletes any pins, settings and saved sign-in.',
    );
  }
});

test('the bubble fetches the removal note when opened and ignores a stale answer', () => {
  const read = (...p) =>
    require('node:fs').readFileSync(require('node:path').join(__dirname, '..', ...p), 'utf8');
  const html = read('shell', 'toolbar.html');
  const open = html.match(/function openBubble\(knownNote\) \{[\s\S]*?\n        \}/)[0];
  assert(/invoke\(\s*'toolbar:star-removal-note'/.test(open));
  assert(/bubbleOpen\(\) && star\.appId === forApp/.test(open));
  assert(/ipcMain\.handle\('toolbar:star-removal-note'/.test(read('shell', 'main.js')));
});

test('the address bar star is offered on the built-in Browser pane as well as custom apps', () => {
  const src = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'shell', 'main.js'),
    'utf8',
  );
  const fn = src.match(/function _starFor\(app, url\) \{[\s\S]*?\n\}/)[0];
  assert(/if \(!_isPinnablePane\(app\)\) return \{ state: 'hidden'/.test(fn));
  assert(!/_customAppIds\.has\(app\)\) return \{ state: 'hidden'/.test(fn));
});

function bubbleHarness() {
  const html = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'shell', 'toolbar.html'),
    'utf8',
  );
  const grab = (re) => html.match(re)[0];
  const code = [
    grab(/function bubbleOpen\(\) \{[\s\S]*?\n        \}\n/),
    grab(/function trapTarget\([\s\S]*?\n        \}\n/),
    'let bubbleReturnFocus = null;',
    grab(/function openBubble\(knownNote\) \{[\s\S]*?\n        \}\n/),
    grab(/function closeBubble\(\) \{[\s\S]*?\n        \}\n/),
    'return { openBubble, closeBubble, trapTarget, bubbleOpen };',
  ].join('\n');
  const el = (id) => ({
    id,
    hidden: false,
    isConnected: true,
    focus() {
      doc.activeElement = this;
    },
    select() {},
  });
  const elStar = el('star');
  const elBubbleName = el('name');
  const elBubbleRemove = el('remove');
  const elBubbleDone = el('done');
  const elBubble = {
    hidden: true,
    contains: (n) => [elBubbleName, elBubbleRemove, elBubbleDone].includes(n),
  };
  const doc = { activeElement: elStar, body: { id: 'body' } };
  const sent = [];
  const fns = new Function(
    'document',
    'elStar',
    'elBubble',
    'elBubbleName',
    'elBubbleNote',
    'star',
    'closeMenu',
    'ipcRenderer',
    'BUBBLE_EXPANDED_H',
    code,
  )(
    doc,
    elStar,
    elBubble,
    elBubbleName,
    { textContent: '' },
    { appId: 'custom-news', name: 'News' },
    () => {},
    { send: (...a) => sent.push(a), invoke: () => new Promise(() => {}) },
    170,
  );
  return { fns, doc, elStar, elBubble, elBubbleName, elBubbleRemove, elBubbleDone, el };
}

test('Tab wraps inside the open bubble in both directions', () => {
  const { fns, elBubbleName, elBubbleRemove, elBubbleDone } = bubbleHarness();
  const order = [elBubbleName, elBubbleRemove, elBubbleDone];
  assert.strictEqual(fns.trapTarget(order, elBubbleDone, false), elBubbleName);
  assert.strictEqual(fns.trapTarget(order, elBubbleName, true), elBubbleDone);
  assert.strictEqual(fns.trapTarget(order, elBubbleName, false), null);
  assert.strictEqual(fns.trapTarget(order, elBubbleRemove, true), null);
  assert.strictEqual(fns.trapTarget(order, { id: 'outside' }, false), elBubbleName);
});

test('closing the bubble returns focus to whatever opened it, or the star', () => {
  const h = bubbleHarness();
  h.fns.openBubble('note');
  assert.strictEqual(h.elBubble.hidden, false);
  h.elBubbleName.focus();
  h.fns.closeBubble();
  assert.strictEqual(h.doc.activeElement, h.elStar);

  const opener = h.el('opener');
  h.doc.activeElement = opener;
  h.fns.openBubble('note');
  h.elBubbleDone.focus();
  h.fns.closeBubble();
  assert.strictEqual(h.doc.activeElement, opener);

  h.doc.activeElement = h.doc.body;
  h.fns.openBubble('note');
  h.elBubbleName.focus();
  h.fns.closeBubble();
  assert.strictEqual(h.doc.activeElement, h.elStar);
});

test('closing by clicking elsewhere does not pull focus back from where the user clicked', () => {
  const h = bubbleHarness();
  h.fns.openBubble('note');
  const other = h.el('other');
  other.focus();
  h.fns.closeBubble();
  assert.strictEqual(h.doc.activeElement, other);
});

test('the bubble is a modal dialog whose keydown handler traps Tab', () => {
  const html = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'shell', 'toolbar.html'),
    'utf8',
  );
  assert(/id="tb-bubble"\s+role="dialog"\s+aria-modal="true"/.test(html));
  assert(/elBubble\.addEventListener\('keydown'[\s\S]*?trapTarget\(/.test(html));
});
