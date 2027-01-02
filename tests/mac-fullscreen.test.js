const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const {
  setMacFullscreenClass,
  syncMacFullscreen,
  bindMacFullscreen,
  bindMacToolbarFullscreen,
} = require('../shell/mac-fullscreen');

function fakeWebContents() {
  const handlers = {};
  const scripts = [];
  return {
    scripts,
    isDestroyed: () => false,
    executeJavaScript(code) {
      scripts.push(code);
      return Promise.resolve();
    },
    on(name, fn) {
      handlers[name] = fn;
    },
    emit(name) {
      handlers[name]();
    },
  };
}

function fakeWindow(fullscreen) {
  const handlers = {};
  return {
    isDestroyed: () => false,
    isFullScreen: () => fullscreen,
    setFullscreen(value) {
      fullscreen = value;
    },
    on(name, fn) {
      handlers[name] = fn;
    },
    emit(name) {
      handlers[name]();
    },
  };
}

test('setMacFullscreenClass toggles the body class on the page', () => {
  const wc = fakeWebContents();
  setMacFullscreenClass(wc, true);
  setMacFullscreenClass(wc, false);
  assert.deepStrictEqual(wc.scripts, [
    'document.body.classList.toggle("mac-fullscreen", true);',
    'document.body.classList.toggle("mac-fullscreen", false);',
  ]);
});

test('setMacFullscreenClass skips a destroyed page', () => {
  const wc = fakeWebContents();
  wc.isDestroyed = () => true;
  setMacFullscreenClass(wc, true);
  assert.deepStrictEqual(wc.scripts, []);
});

test('entering and leaving full screen updates the window page', () => {
  const win = fakeWindow(false);
  const wc = fakeWebContents();
  bindMacFullscreen(win, wc);
  win.setFullscreen(true);
  win.emit('enter-full-screen');
  win.setFullscreen(false);
  win.emit('leave-full-screen');
  assert.deepStrictEqual(wc.scripts, [
    'document.body.classList.toggle("mac-fullscreen", true);',
    'document.body.classList.toggle("mac-fullscreen", false);',
  ]);
});

test('a reloaded window page gets the current full screen state back', () => {
  const win = fakeWindow(true);
  const wc = fakeWebContents();
  bindMacFullscreen(win, wc);
  wc.emit('did-finish-load');
  assert.deepStrictEqual(wc.scripts, ['document.body.classList.toggle("mac-fullscreen", true);']);
});

test('a load that arrives after the window closed does nothing', () => {
  const wc = fakeWebContents();
  syncMacFullscreen(null, wc);
  const win = fakeWindow(true);
  bindMacFullscreen(win, wc);
  win.isDestroyed = () => true;
  win.isFullScreen = () => {
    throw new TypeError('Object has been destroyed');
  };
  wc.emit('did-finish-load');
  assert.deepStrictEqual(wc.scripts, []);
});

test('a popup toolbar follows its window in and out of full screen', () => {
  const win = fakeWindow(true);
  const wc = fakeWebContents();
  const sent = [];
  wc.send = (channel, value) => sent.push([channel, value]);
  bindMacToolbarFullscreen(win, wc);
  wc.emit('did-finish-load');
  win.emit('leave-full-screen');
  win.emit('enter-full-screen');
  wc.isDestroyed = () => true;
  win.emit('leave-full-screen');
  assert.deepStrictEqual(sent, [
    ['shell:fullscreen', true],
    ['shell:fullscreen', false],
    ['shell:fullscreen', true],
  ]);
});

test('popup toolbars and the main window are bound to full screen changes', () => {
  const main = fs.readFileSync(path.join(__dirname, '..', 'shell', 'main.js'), 'utf8');
  assert.ok(main.includes('bindMacToolbarFullscreen(childWin, childToolbar.webContents)'));
  assert.ok(main.includes("win.on('enter-full-screen', () => _pushMacFullscreen(true));"));
  assert.ok(main.includes("win.on('leave-full-screen', () => _pushMacFullscreen(false));"));
  assert.ok(main.includes("toolbarWc.send('shell:fullscreen', !!fullscreen);"));
  const toolbar = fs.readFileSync(path.join(__dirname, '..', 'shell', 'toolbar.html'), 'utf8');
  assert.ok(toolbar.includes("ipcRenderer.on('shell:fullscreen'"));
});

test('the builder titlebar inset is dropped only outside full screen', () => {
  const html = fs.readFileSync(
    path.join(__dirname, '..', 'web', 'static', 'workflow-builder.html'),
    'utf8',
  );
  assert.ok(html.includes('body.mac:not(.mac-fullscreen) .tb {'));
  assert.ok(!html.includes('body.mac .tb {'));
});

test('a builder window is bound to full screen changes', () => {
  const main = fs.readFileSync(path.join(__dirname, '..', 'shell', 'main.js'), 'utf8');
  assert.ok(main.includes('bindMacFullscreen(childWin, childView.webContents)'));
});

test('the main Gator view gets the full screen state back after each load', () => {
  const main = fs.readFileSync(path.join(__dirname, '..', 'shell', 'main.js'), 'utf8');
  assert.match(
    main,
    /gatorView\.webContents\.on\('did-finish-load', \(\) => \{\r?\n\s+_gatorSplitApplied = null;\r?\n\s+if \(IS_MAC\) syncMacFullscreen\(win, gatorView\.webContents\);/,
  );
});

test('the reloaded main toolbar gets the full screen state back', () => {
  const main = fs.readFileSync(path.join(__dirname, '..', 'shell', 'main.js'), 'utf8');
  const start = main.indexOf("toolbarView.webContents.on('did-finish-load'");
  assert.notStrictEqual(start, -1);
  const handler = main.slice(
    start,
    main.indexOf('win.contentView.addChildView(toolbarView)', start),
  );
  assert.ok(handler.includes('_pushMacFullscreen(win.isFullScreen())'));
});

test('the shell toolbar reserves room for the traffic lights, less in full screen', () => {
  const toolbar = fs.readFileSync(path.join(__dirname, '..', 'shell', 'toolbar.html'), 'utf8');
  assert.ok(toolbar.includes("document.body.classList.toggle('darwin', isMac);"));
  assert.match(toolbar, /body\.darwin \.tb-drag-spacer \{\s*flex: 0 0 80px;\s*\}/);
  assert.match(toolbar, /body\.darwin\.fullscreen \.tb-drag-spacer \{\s*flex: 0 0 48px;\s*\}/);
});
