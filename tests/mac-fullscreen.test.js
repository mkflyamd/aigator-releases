const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { setMacFullscreenClass, bindMacFullscreen } = require('../shell/mac-fullscreen');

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
  assert.ok(main.includes("gatorView.webContents.on('did-finish-load', () => {\n    _gatorSplitApplied = null;\n    if (IS_MAC) setMacFullscreenClass(gatorView.webContents, win.isFullScreen());"));
});
