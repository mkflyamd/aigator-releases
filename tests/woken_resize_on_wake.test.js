// A woken session reconnects and sends its size, but only once the terminal has been fitted:
// a never-fitted xterm still holds its 80x24 default. The real _genAgentConnect runs against
// a fake WebSocket, and the "woken" message is delivered to its onmessage handler.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'tp-generic-agent-terminal.js'),
  'utf8',
);
const helpers = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'tp-term-helpers.js'),
  'utf8',
);

function fn(name, text = source) {
  const match = text.match(new RegExp(`function ${name}\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}`));
  assert(match, `${name} not found`);
  return match[0];
}

class FakeSocket {
  constructor(url) {
    this.url = url;
    this.readyState = FakeSocket.OPEN;
    this.sent = [];
    FakeSocket.last = this;
  }

  send(data) {
    this.sent.push(JSON.parse(data));
  }
}
FakeSocket.OPEN = 1;

function wokenSession({ fitted, lastSize = null }) {
  const ctx = {
    WebSocket: FakeSocket,
    location: { protocol: 'http:', host: 'localhost' },
    _ocNoteEcho: () => {},
    _genAgentClearReconnecting: () => {},
    _genAgentReportVisible: () => {},
    _genAgentShowWokenBanner: () => {},
    _genAgentMountRibbon: () => {},
    _ocFit: () => {},
    _genAgentArmNoOutputWatchdog: () => {},
    setTimeout: () => ({}),
    clearTimeout: () => {},
  };
  vm.createContext(ctx);
  vm.runInContext(fn('_genAgentConnect'), ctx);
  vm.runInContext(fn('_ocSendSize', helpers), ctx);
  const sess = {
    ptySessionId: 'pty-1',
    term: { cols: 132, rows: 43, reset() {}, focus() {} },
    container: { querySelector: () => null },
    _awaitingWake: true,
  };
  if (fitted) sess._ocFitted = true;
  if (lastSize) sess._sentSize = lastSize;
  ctx._genAgentConnect(sess);
  return FakeSocket.last;
}

function deliverWoken(socket) {
  socket.onmessage({ data: JSON.stringify({ type: 'woken' }) });
}

{
  const socket = wokenSession({ fitted: true });
  deliverWoken(socket);
  assert.deepStrictEqual(socket.sent, [{ type: 'resize', cols: 132, rows: 43 }]);
}

{
  const socket = wokenSession({ fitted: false });
  deliverWoken(socket);
  assert.deepStrictEqual(
    socket.sent,
    [],
    'a never-fitted terminal does not send its 80x24 default',
  );
}

{
  const socket = wokenSession({ fitted: true, lastSize: { cols: 132, rows: 43 } });
  socket.onopen();
  assert.deepStrictEqual(
    socket.sent,
    [{ type: 'resize', cols: 132, rows: 43 }],
    'a reconnect sends its size even when it matches the last frame',
  );
}

console.log('woken resize on wake: ok');
