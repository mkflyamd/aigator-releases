const test = require('node:test');
const assert = require('node:assert');
const { createStarController } = require('../web/static/custom-app-star.js');

function harness({ failRemove = false, failClear = false } = {}) {
  const log = [];
  const toasts = [];
  const app = { id: 'custom-news', name: 'News', url: 'https://news.example.com' };
  const controller = createStarController({
    api: {
      create: async (name, url) => (log.push(['api.create', name, url]), { ...app, name, url }),
      rename: async (id, name) => (log.push(['api.rename', id, name]), { ...app, name }),
      remove: async (id) => {
        log.push(['api.remove', id]);
        if (failRemove) throw new Error('HTTP 500');
      },
    },
    shell: {
      createCustomApp: async (a) => log.push(['shell.create', a.id]),
      customAppSetHidden: async (id, h) => log.push(['shell.hidden', id, h]),
      customAppRenamed: async (id, n) => log.push(['shell.renamed', id, n]),
      customAppClearData: async (id) => {
        log.push(['shell.clearData', id]);
        return failClear ? { ok: false, error: 'EBUSY' } : { ok: true };
      },
      customAppTeardown: async (id) => log.push(['shell.teardown', id]),
      customAppOpenRename: (id) => log.push(['shell.openRename', id]),
    },
    ui: {
      registerApp: (a) => log.push(['ui.register', a.id]),
      unregisterApp: (id) => log.push(['ui.unregister', id]),
      relabelApp: (id, n) => log.push(['ui.relabel', id, n]),
      getApp: (id) => (id === app.id ? app : null),
      closeIfActive: (id) => log.push(['ui.close', id]),
      showApp: (id) => log.push(['ui.show', id]),
      reloadList: () => log.push(['ui.reload']),
      toast: (t) => {
        const handle = {
          ...t,
          dismissed: false,
          dismiss() {
            handle.dismissed = true;
          },
        };
        toasts.push(handle);
        return handle;
      },
    },
  });
  return { controller, log, toasts, app };
}

const names = (log) => log.map((l) => l[0]);

test('add creates the app, registers it, shows it and offers Undo', async () => {
  const { controller, log, toasts } = harness();
  await controller.handle({ kind: 'add', url: 'https://news.example.com', name: 'News' });
  assert.deepStrictEqual(names(log), [
    'api.create',
    'shell.create',
    'ui.register',
    'ui.reload',
    'ui.show',
  ]);
  assert.strictEqual(toasts[0].message, 'Added to your web apps');
  assert.deepStrictEqual(
    toasts[0].actions.map((a) => a.label),
    ['Rename', 'Undo'],
  );
});

test('Rename on the add toast opens the toolbar bubble for the new app and keeps it', async () => {
  const { controller, log, toasts } = harness();
  await controller.handle({ kind: 'add', url: 'https://news.example.com', name: 'News' });
  log.length = 0;
  toasts[0].actions[0].run();
  assert.deepStrictEqual(log, [['shell.openRename', 'custom-news']]);
});

test('Undo on the add toast deletes the app for real', async () => {
  const { controller, log, toasts } = harness();
  await controller.handle({ kind: 'add', url: 'https://news.example.com', name: 'News' });
  log.length = 0;
  await toasts[0].actions[1].run();
  assert.deepStrictEqual(names(log), [
    'shell.hidden',
    'ui.close',
    'ui.unregister',
    'shell.clearData',
    'api.remove',
    'shell.teardown',
    'ui.reload',
  ]);
});

test('rename patches the app and relabels the dock', async () => {
  const { controller, log } = harness();
  await controller.handle({ kind: 'rename', appId: 'custom-news', name: 'World News' });
  assert.deepStrictEqual(log.slice(0, 3), [
    ['api.rename', 'custom-news', 'World News'],
    ['ui.relabel', 'custom-news', 'World News'],
    ['shell.renamed', 'custom-news', 'World News'],
  ]);
});

test('a rejected rename never reaches the shell', async () => {
  const h = harness();
  const failing = createStarController({
    api: {
      rename: async () => {
        throw new Error('HTTP 500');
      },
    },
    shell: { customAppRenamed: async () => h.log.push(['shell.renamed']) },
    ui: { relabelApp: () => h.log.push(['ui.relabel']), reloadList: () => {} },
  });
  await assert.rejects(failing.handle({ kind: 'rename', appId: 'custom-news', name: 'X' }));
  assert.deepStrictEqual(h.log, []);
});

test('the shell keeps the pane when saved sign-in cannot be cleared and syncs confirmed renames', () => {
  const src = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'shell', 'main.js'),
    'utf8',
  );
  const clear = src.match(/ipcMain\.handle\('custom-app:clear-data'[\s\S]*?\n\}\);/)[0];
  assert(/clearStorageData\(\)/.test(clear) && /ok: false/.test(clear));
  assert(!/catch \{\}/.test(clear));
  const teardown = src.match(/ipcMain\.handle\('custom-app:teardown'[\s\S]*?\n\}\);/)[0];
  assert(!/clearStorageData/.test(teardown));
  const renamed = src.match(/ipcMain\.handle\('custom-app:renamed'[\s\S]*?\n\}\);/)[0];
  assert(/pane\.name = /.test(renamed) && /_toolbarPushState\(\)/.test(renamed));
});

test('remove hides the app first and deletes nothing until the Undo window ends', async () => {
  const { controller, log, toasts } = harness();
  await controller.handle({ kind: 'remove', appId: 'custom-news' });
  assert.deepStrictEqual(names(log), ['shell.hidden', 'ui.close', 'ui.unregister']);
  assert.strictEqual(toasts[0].message, 'Removed News from your web apps');
  assert(controller.hasPending());
});

test('Undo restores the pane and the dock entry, reopens the app, and deletes nothing', async () => {
  const { controller, log, toasts } = harness();
  await controller.handle({ kind: 'remove', appId: 'custom-news' });
  log.length = 0;
  await toasts[0].actions[0].run();
  assert.deepStrictEqual(log, [
    ['shell.hidden', 'custom-news', false],
    ['ui.register', 'custom-news'],
    ['ui.show', 'custom-news'],
  ]);
  assert(!controller.hasPending());
  assert(toasts[0].dismissed);
});

test('expiry deletes the app and its pane', async () => {
  const { controller, log, toasts } = harness();
  await controller.handle({ kind: 'remove', appId: 'custom-news' });
  log.length = 0;
  await toasts[0].onExpire();
  assert.deepStrictEqual(names(log), [
    'shell.clearData',
    'api.remove',
    'shell.teardown',
    'ui.reload',
  ]);
  assert(!controller.hasPending());
});

test('a failed delete on expiry unhides the pane, tells the user and relists the app', async () => {
  const warn = console.warn;
  console.warn = () => {};
  try {
    const { controller, log, toasts } = harness({ failRemove: true });
    await controller.handle({ kind: 'remove', appId: 'custom-news' });
    log.length = 0;
    await toasts[0].onExpire();
    assert.deepStrictEqual(log, [
      ['shell.clearData', 'custom-news'],
      ['api.remove', 'custom-news'],
      ['shell.hidden', 'custom-news', false],
      ['ui.reload'],
    ]);
    assert.match(toasts[1].message, /Could not remove News/);
    assert(!controller.hasPending());
  } finally {
    console.warn = warn;
  }
});

test('a failed delete on Undo of an add also unhides the pane and tells the user', async () => {
  const warn = console.warn;
  console.warn = () => {};
  try {
    const { controller, log, toasts } = harness({ failRemove: true });
    await controller.handle({ kind: 'add', url: 'https://news.example.com', name: 'News' });
    log.length = 0;
    await toasts[0].actions[1].run();
    assert.deepStrictEqual(names(log), [
      'shell.hidden',
      'ui.close',
      'ui.unregister',
      'shell.clearData',
      'api.remove',
      'shell.hidden',
      'ui.reload',
    ]);
    assert.deepStrictEqual(log[5], ['shell.hidden', 'custom-news', false]);
    assert.match(toasts[1].message, /Could not remove News/);
  } finally {
    console.warn = warn;
  }
});

test('a second removal commits the first immediately', async () => {
  const { controller, log } = harness();
  await controller.handle({ kind: 'remove', appId: 'custom-news' });
  log.length = 0;
  await controller.handle({ kind: 'remove', appId: 'custom-news' });
  assert.deepStrictEqual(names(log).slice(0, 2), ['shell.clearData', 'api.remove']);
});

test('a failed sign-in clear keeps the app, never deletes it on the server and offers a working retry', async () => {
  const warn = console.warn;
  console.warn = () => {};
  try {
    const h = harness({ failClear: true });
    await h.controller.handle({ kind: 'remove', appId: 'custom-news' });
    h.log.length = 0;
    await h.toasts[0].onExpire();
    assert.deepStrictEqual(h.log, [
      ['shell.clearData', 'custom-news'],
      ['shell.hidden', 'custom-news', false],
      ['ui.reload'],
    ]);
    assert.match(h.toasts[1].message, /saved sign-in could not be cleared/);
    assert.deepStrictEqual(
      h.toasts[1].actions.map((a) => a.label),
      ['Try again'],
    );
    h.log.length = 0;
    await h.toasts[1].actions[0].run();
    assert.deepStrictEqual(names(h.log).slice(0, 4), [
      'shell.hidden',
      'ui.close',
      'ui.unregister',
      'shell.clearData',
    ]);
    assert(!names(h.log).includes('api.remove'));
  } finally {
    console.warn = warn;
  }
});

test('custom app names from page titles are never interpolated into innerHTML unescaped', () => {
  const src = require('node:fs').readFileSync(
    require('node:path').join(__dirname, '..', 'web', 'static', 'app.js'),
    'utf8',
  );
  assert(!/\$\{s\.label\}/.test(src), 'slash menu badge escapes the label');
  assert(
    !/aria-label="Remove \$\{skill\.label\}/.test(src),
    'chip aria-label is set through the DOM',
  );
});

test('Settings shows a one-line empty state that teaches the address bar star', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const js = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
  assert(
    js.includes(
      'No web apps yet. Open any site, then click the star in the address bar to add it.',
    ),
  );
  assert(js.includes("empty.className = 'custom-apps-empty'"));
});

test('Settings Remove names what is deleted and tears down the pane and saved sign-in', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const js = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
  const fn = js.match(/async function _removeCustomApp[\s\S]*?\n\}/)[0];
  assert(fn.includes('/api/web-pins/count?app_id='));
  assert(fn.includes('will be deleted.'));
  assert(fn.includes("'Its settings and saved sign-in'"));
  assert(fn.includes('customAppTeardown(appId)'));
  assert(fn.indexOf('customAppClearData(appId)') > -1);
  assert(fn.indexOf('customAppClearData(appId)') < fn.indexOf("method: 'DELETE'"));
});

test('only one star toast shows at a time and the empty state uses the readable dim text token', () => {
  const read = (...p) =>
    require('node:fs').readFileSync(require('node:path').join(__dirname, '..', ...p), 'utf8');
  const js = read('web', 'static', 'custom-app-star.js');
  assert(/if \(currentToast\) currentToast\.dismiss\(\)/.test(js));
  const css = read('web', 'static', 'style.css');
  assert(/\.custom-apps-empty \{[^}]*color: var\(--text-dim\)/.test(css));
});
