const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.join(__dirname, '..');
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8');

function loadHandler(answer) {
  const calls = { confirm: [], open: [] };
  const window = {
    confirm: (text) => (calls.confirm.push(text), answer),
    open: (...args) => (calls.open.push(args), null),
  };
  vm.runInNewContext(read('web/static/term-links.js'), { window });
  return { handler: window.gatorTermLinkHandler, calls };
}

test('a confirmed link is opened with its address, not through a blank window', () => {
  const { handler, calls } = loadHandler(true);
  handler.activate({}, 'https://example.test/auth?a=1');
  assert.deepStrictEqual(calls.open, [['https://example.test/auth?a=1', '_blank', 'noopener']]);
  assert.match(calls.confirm[0], /https:\/\/example\.test\/auth\?a=1/);
});

test('a cancelled link is not opened', () => {
  const { handler, calls } = loadHandler(false);
  handler.activate({}, 'https://example.test/');
  assert.strictEqual(calls.open.length, 0);
});

test('only web links are offered', () => {
  const { handler, calls } = loadHandler(true);
  handler.activate({}, 'file:///C:/Windows/System32/calc.exe');
  handler.activate({}, 'javascript:alert(1)');
  assert.strictEqual(calls.confirm.length + calls.open.length, 0);
});

test('every terminal uses the handler', () => {
  for (const file of ['terminal.js', 'tp-term-helpers.js', 'terminal-popout.js']) {
    const source = read('web/static/' + file);
    const terminals = source.match(/new Terminal\(\{/g).length;
    const handled = source.match(/linkHandler: window\.gatorTermLinkHandler/g)?.length || 0;
    assert.strictEqual(handled, terminals, file);
  }
});

test('both pages load the handler before the terminals', () => {
  const index = read('web/static/index.html');
  assert.ok(index.indexOf('/static/term-links.js') !== -1);
  assert.ok(index.indexOf('/static/term-links.js') < index.indexOf('/static/terminal.js'));
  const popout = read('web/static/terminal-popout.html');
  assert.ok(popout.indexOf('/static/term-links.js') !== -1);
  assert.ok(popout.indexOf('/static/term-links.js') < popout.indexOf('/static/terminal-popout.js'));
});

test('the pop-out window sends only web links to the default browser', () => {
  const main = read('shell/main.js');
  const start = main.indexOf('popout.webContents.setWindowOpenHandler');
  const source = main.slice(start, main.indexOf("popout.webContents.on('will-navigate'", start));
  const opened = [];
  let handler;
  vm.runInNewContext(source, {
    popout: { webContents: { setWindowOpenHandler: (fn) => (handler = fn) } },
    shell: { openExternal: async (url) => opened.push(url) },
  });
  const urls = ['https://example.test/a', 'file:///C:/Windows/System32/calc.exe', 'about:blank'];
  for (const url of urls) assert.strictEqual(handler({ url }).action, 'deny');
  assert.deepStrictEqual(opened, ['https://example.test/a']);
});
