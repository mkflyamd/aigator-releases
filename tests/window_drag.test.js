const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { test } = require('node:test');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const start = app.indexOf('(function setupManualWindowDrag() {');
const source = app.slice(start, app.indexOf('\n})();', start) + '\n})();'.length);

const ROW = '.gator-terminal-panel.fullscreen .gtp-tabs';

function load(platform) {
  const drags = [];
  const surfaceListeners = {};
  const documentListeners = {};
  const bodyClasses = [];
  const window = {
    gatorShell: { isShell: true, platform, winDragStart: (x, y) => drags.push([x, y]) },
    addEventListener() {},
  };
  const document = {
    body: { classList: { add: (name) => bodyClasses.push(name) } },
    querySelectorAll: (selector) =>
      selector.split(', ').map((name) => ({
        addEventListener: (type, fn) => (surfaceListeners[name] = fn),
      })),
    addEventListener: (type, fn) => (documentListeners[type] = fn),
  };
  new Function('window', 'document', source)(window, document);
  return { drags, surfaceListeners, documentListeners, bodyClasses };
}

// `inside` lists what the pressed element sits in, as closest() would find it.
function press(listener, ...inside) {
  listener({
    button: 0,
    screenX: 5,
    screenY: 6,
    preventDefault() {},
    target: {
      closest: (selector) =>
        inside.some((name) => selector.split(', ').includes(name)) ? {} : null,
    },
  });
}

test('the Settings header drags the window on macOS only', () => {
  assert.deepStrictEqual(Object.keys(load('darwin').surfaceListeners), [
    '.topbar',
    '.smodal-header',
  ]);
  for (const platform of ['win32', 'linux']) {
    assert.deepStrictEqual(Object.keys(load(platform).surfaceListeners), ['.topbar']);
  }
});

test('the full screen terminal tab row drags the window on macOS, its tabs do not', () => {
  const mac = load('darwin');
  press(mac.documentListeners.mousedown, ROW);
  assert.deepStrictEqual(mac.drags, [[5, 6]]);
  press(mac.documentListeners.mousedown, ROW, '.gtp-tab');
  press(mac.documentListeners.mousedown, ROW, 'button');
  press(mac.documentListeners.mousedown);
  assert.deepStrictEqual(mac.drags, [[5, 6]]);
  assert.strictEqual(load('win32').documentListeners.mousedown, undefined);
});

test('only macOS marks the page with platform-darwin', () => {
  assert.deepStrictEqual(load('darwin').bodyClasses, ['platform-darwin']);
  assert.deepStrictEqual(load('win32').bodyClasses, []);
  assert.deepStrictEqual(load('linux').bodyClasses, []);
});

test('a full screen window cannot be dragged', () => {
  const main = fs.readFileSync(path.join(__dirname, '..', 'shell', 'main.js'), 'utf8');
  const from = main.indexOf("ipcMain.on('win:drag-start'");
  const block = main.slice(from, main.indexOf("ipcMain.on('win:drag-move'", from));
  const states = new Map();
  let handler;
  let fullscreen = true;
  const target = {
    isFullScreen: () => fullscreen,
    isMaximized: () => false,
    getBounds: () => ({ x: 0, y: 0, width: 10, height: 10 }),
  };
  new Function('ipcMain', 'dragStates', '_windowForSender', block)(
    { on: (channel, fn) => (handler = fn) },
    states,
    () => target,
  );
  handler({ sender: { id: 1 } }, { screenX: 1, screenY: 2 });
  assert.strictEqual(states.size, 0);
  fullscreen = false;
  handler({ sender: { id: 1 } }, { screenX: 1, screenY: 2 });
  assert.strictEqual(states.size, 1);
});
