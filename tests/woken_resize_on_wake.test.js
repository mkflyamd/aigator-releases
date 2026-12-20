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

function fn(name) {
  const match = source.match(new RegExp(`function ${name}\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}`));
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

function wokenSession({ fitted }) {
  const ctx = {
    WebSocket: FakeSocket,
    location: { protocol: 'http:', host: 'localhost' },
    _ocNoteEcho: (s) => {
      s._quietUntil = 1;
    },
    _genAgentClearReconnecting: () => {},
    _genAgentReportVisible: () => {},
    _genAgentShowWokenBanner: () => {},
    setTimeout: () => ({}),
    clearTimeout: () => {},
  };
  vm.createContext(ctx);
  vm.runInContext(fn('_genAgentConnect'), ctx);
  const sess = {
    ptySessionId: 'pty-1',
    term: { cols: 132, rows: 43, reset() {} },
    container: { querySelector: () => null },
    _awaitingWake: true,
  };
  if (fitted) sess._ocFitted = true;
  ctx._genAgentConnect(sess);
  return { socket: FakeSocket.last, sess };
}

function deliverWoken(socket) {
  socket.onmessage({ data: JSON.stringify({ type: 'woken' }) });
}

{
  const { socket, sess } = wokenSession({ fitted: true });
  deliverWoken(socket);
  assert.deepStrictEqual(socket.sent, [{ type: 'resize', cols: 132, rows: 43 }]);
  assert.strictEqual(sess._quietUntil, 1, 'the resize repaint is kept out of session history');
}

{
  const { socket, sess } = wokenSession({ fitted: false });
  deliverWoken(socket);
  assert.deepStrictEqual(
    socket.sent,
    [],
    'a never-fitted terminal does not send its 80x24 default',
  );
  assert.strictEqual(sess._quietUntil, undefined);
}

console.log('woken resize on wake: ok');
