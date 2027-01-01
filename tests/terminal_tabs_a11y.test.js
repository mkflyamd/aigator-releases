// The terminal tab strips expose tab semantics (role, selection, panel links, keyboard) and name their
// glyph buttons; the pop-out status line is a live region that announces connection changes.
// Runs the real shipped scripts against a small fake DOM.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const STATIC = path.join(__dirname, '..', 'web', 'static');
const read = (name) => fs.readFileSync(path.join(STATIC, name), 'utf8');

class ClassList {
  constructor(el) {
    this.el = el;
  }
  _names() {
    return this.el.className.split(/\s+/).filter(Boolean);
  }
  add(...names) {
    this.el.className = [...new Set([...this._names(), ...names])].join(' ');
  }
  remove(...names) {
    this.el.className = this._names()
      .filter((n) => !names.includes(n))
      .join(' ');
  }
  contains(name) {
    return this._names().includes(name);
  }
  toggle(name, force) {
    const on = force === undefined ? !this.contains(name) : !!force;
    if (on) this.add(name);
    else this.remove(name);
    return on;
  }
}

class El {
  constructor(doc, tag) {
    this.doc = doc;
    this.tag = tag;
    this.children = [];
    this.parentElement = null;
    this.attrs = {};
    this.dataset = {};
    this.listeners = {};
    this.style = { setProperty() {}, removeProperty() {} };
    this.className = '';
    this.classList = new ClassList(this);
    this.textContent = '';
    this.isContentEditable = false;
    this.id = '';
    this.title = '';
  }
  get parentNode() {
    return this.parentElement;
  }
  get firstChild() {
    return this.children[0] || null;
  }
  get previousSibling() {
    return null;
  }
  get nextSibling() {
    return null;
  }
  set innerHTML(v) {
    this.children.forEach((c) => (c.parentElement = null));
    this.children = [];
  }
  get innerHTML() {
    return '';
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  getAttribute(name) {
    return name in this.attrs ? this.attrs[name] : null;
  }
  appendChild(child) {
    if (child.parentElement) child.remove();
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  append(...nodes) {
    nodes.forEach((n) => this.appendChild(n));
  }
  insertBefore(child, ref) {
    if (child.parentElement) child.remove();
    child.parentElement = this;
    const at = ref ? this.children.indexOf(ref) : -1;
    if (at < 0) this.children.push(child);
    else this.children.splice(at, 0, child);
    return child;
  }
  removeChild(child) {
    child.remove();
    return child;
  }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.parentElement = null;
  }
  addEventListener(name, fn) {
    (this.listeners[name] = this.listeners[name] || []).push(fn);
  }
  removeEventListener() {}
  matches(sel) {
    if (sel.startsWith('#')) return this.id === sel.slice(1);
    if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
    const attr = sel.match(/^\[(\w+)="([^"]*)"\]$/);
    if (attr) return this.getAttribute(attr[1]) === attr[2];
    return false;
  }
  querySelectorAll(sel, out = []) {
    this.children.forEach((c) => {
      if (c.matches(sel)) out.push(c);
      c.querySelectorAll(sel, out);
    });
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  focus() {
    this.doc.activeElement = this;
  }
  getBoundingClientRect() {
    return { height: 0, width: 0 };
  }
  scrollIntoView() {}
  closest() {
    return null;
  }
  get isConnected() {
    let el = this;
    while (el.parentElement) el = el.parentElement;
    return el === this.doc.body;
  }
  replaceWith(next) {
    const parent = this.parentElement;
    if (!parent) return;
    parent.insertBefore(next, this);
    this.remove();
  }
  // A key pressed while `target` has focus: fires on the target, then bubbles to its ancestors.
  press(key) {
    const event = {
      key,
      target: this,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
    };
    for (let el = this; el; el = el.parentElement)
      (el.listeners.keydown || []).forEach((fn) => fn(event));
    return event;
  }
  click() {
    const event = { target: this, preventDefault() {}, stopPropagation() {} };
    for (let el = this; el; el = el.parentElement)
      (el.listeners.click || []).forEach((fn) => fn(event));
  }
}

function makeDocument() {
  const doc = { activeElement: null, listeners: {} };
  doc.createElement = (tag) => new El(doc, tag);
  doc.body = new El(doc, 'body');
  doc.documentElement = new El(doc, 'html');
  doc.byId = {};
  doc.getElementById = (id) => {
    const find = (el) => {
      if (el.id === id) return el;
      for (const c of el.children) {
        const hit = find(c);
        if (hit) return hit;
      }
      return null;
    };
    return find(doc.body);
  };
  doc.querySelector = (sel) => {
    const nested = sel.match(/^#(\S+) (.+)$/);
    if (nested) {
      const root = doc.getElementById(nested[1]);
      return root ? root.querySelector(nested[2]) : null;
    }
    return doc.body.querySelector(sel);
  };
  doc.querySelectorAll = (sel) => doc.body.querySelectorAll(sel);
  doc.addEventListener = (name, fn) => (doc.listeners[name] = fn);
  doc.documentElement.getAttribute = () => 'dark';
  return doc;
}

function makeContext(extra = {}) {
  const document = makeDocument();
  const ctx = {
    document,
    console,
    setTimeout: () => 0,
    setInterval: () => 0,
    clearTimeout() {},
    localStorage: { getItem: () => null, setItem() {} },
    addEventListener() {},
    ...extra,
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(read('tab-a11y.js'), ctx);
  return ctx;
}

const tabsOf = (strip) => strip.querySelectorAll('[role="tab"]');
const sels = (tabs) => tabs.map((t) => t.getAttribute('aria-selected'));
const tabindexes = (tabs) => tabs.map((t) => t.getAttribute('tabindex'));

// ── Agent terminals: the tab strip in the project header ────────────────────────

function agentStrip(order = ['a', 'b', 'c'], activeId = 'a', { popOut = false } = {}) {
  const ctx = makeContext({
    tpState: { type: 'code_agent' },
    _caSessionKey: (id) => id,
    _activeTabId: 'T',
    // app.js owns the tab-arrow helpers; this sandbox loads only the terminal scripts.
    _wireTabScrollArrows: () => () => {},
    _tabRevealInfo: () => ({ outOfView: false, target: 0 }),
    WebSocket: class {},
    DOMParser: class {
      parseFromString() {
        return { body: { childNodes: [] } };
      }
    },
  });
  if (popOut) ctx.gatorShell = { popOutTerminal: async () => true };
  const header = ctx.document.createElement('div');
  header.id = 'tp-detail-header';
  ctx.document.body.appendChild(header);
  // index.html loads tp-term-helpers.js and tab-model-chip.js before tp-generic-agent-terminal.js; keep that order.
  vm.runInContext(read('tp-term-helpers.js'), ctx);
  vm.runInContext(read('tab-model-chip.js'), ctx);
  vm.runInContext(read('tp-generic-agent-terminal.js'), ctx);
  const calls = [];
  ctx.calls = calls;
  ctx._genAgentActivateSession = (tabId, id) => {
    calls.push(['activate', id]);
    vm.runInContext(
      `_genAgentTerminals['T'].activeId = ${JSON.stringify(id)}; _genAgentUpdateActiveTab('T');`,
      ctx,
    );
  };
  const sessions = {};
  order.forEach((id) => {
    const container = ctx.document.createElement('div');
    sessions[id] = { label: 'Claude ' + id, agent: 'claude', ptySessionId: id, container };
  });
  ctx.__state = { termsEl: null, sessions, order: [...order], activeId, seq: order.length };
  vm.runInContext(`_genAgentTerminals['T'] = __state; _genAgentRenderTabs('T');`, ctx);
  const strip = ctx.document.getElementById(vm.runInContext(`_genAgentHeaderTabStripId()`, ctx));
  return { ctx, strip, sessions };
}

test('agent tabs are real tabs in a named tablist, one selected and one tab stop', () => {
  const { strip } = agentStrip();
  const list = strip.querySelector('[role="tablist"]');
  assert.equal(list.getAttribute('aria-label'), 'Terminal sessions');
  const tabs = tabsOf(list);
  assert.equal(tabs.length, 3);
  assert.deepEqual(sels(tabs), ['true', 'false', 'false']);
  assert.deepEqual(tabindexes(tabs), ['0', '-1', '-1']);
});

test('each agent tab controls its terminal panel and the panel is labelled by the tab', () => {
  const { strip, sessions } = agentStrip();
  tabsOf(strip).forEach((tab, i) => {
    const panel = sessions[['a', 'b', 'c'][i]].container;
    assert.equal(panel.getAttribute('role'), 'tabpanel');
    assert.equal(tab.getAttribute('aria-controls'), panel.id);
    assert.equal(panel.getAttribute('aria-labelledby'), tab.id);
    assert.ok(tab.id && panel.id);
  });
  const ids = tabsOf(strip).map((t) => t.id);
  assert.equal(new Set(ids).size, ids.length);
});

test('Enter and Space activate the focused agent tab', () => {
  for (const key of ['Enter', ' ']) {
    const { ctx, strip } = agentStrip();
    const tab = tabsOf(strip)[1];
    tab.focus();
    const event = tab.press(key);
    assert.deepEqual(ctx.calls, [['activate', 'b']]);
    assert.ok(event.defaultPrevented);
    assert.deepEqual(sels(tabsOf(strip)), ['false', 'true', 'false']);
    assert.deepEqual(tabindexes(tabsOf(strip)), ['-1', '0', '-1']);
  }
});

test('arrow keys, Home and End move focus between agent tabs without activating', () => {
  const { ctx, strip } = agentStrip();
  const [a, b, c] = tabsOf(strip);
  a.focus();
  a.press('ArrowRight');
  assert.equal(ctx.document.activeElement, b);
  b.press('ArrowRight');
  assert.equal(ctx.document.activeElement, c);
  c.press('ArrowRight');
  assert.equal(ctx.document.activeElement, a, 'wraps to the first tab');
  a.press('ArrowLeft');
  assert.equal(ctx.document.activeElement, c, 'wraps to the last tab');
  c.press('Home');
  assert.equal(ctx.document.activeElement, a);
  a.press('End');
  assert.equal(ctx.document.activeElement, c);
  assert.deepEqual(ctx.calls, [], 'moving focus does not switch the terminal');
  assert.deepEqual(
    tabindexes(tabsOf(strip)),
    ['-1', '-1', '0'],
    'the focused tab is the one tab stop',
  );
});

test('keys pressed on a control inside a tab do not activate or move the tab', () => {
  const { ctx, strip } = agentStrip();
  const tab = tabsOf(strip)[1];
  const close = tab.querySelector('.gtp-tab-close');
  close.focus();
  const event = close.press('Enter');
  assert.ok(!event.defaultPrevented);
  assert.deepEqual(ctx.calls, []);
  close.press('ArrowRight');
  assert.equal(ctx.document.activeElement, close);
});

test('the session actions and close buttons have explicit names, as does the new-terminal button', () => {
  const { strip } = agentStrip(['a', 'b'], 'a', { popOut: true });
  const tab = tabsOf(strip)[0];
  const buttons = tab.children.filter((c) => c.tag === 'button');
  assert.deepEqual(
    buttons.map((b) => b.getAttribute('aria-label')),
    ['Session actions', 'Close Claude a'],
  );
  assert.equal(buttons[0].getAttribute('aria-haspopup'), 'menu');
  assert.equal(strip.querySelector('.gtp-tab-new').getAttribute('aria-label'), 'New terminal');
});

test('a Claude tab keeps its plain name; the model lives in the ribbon, not the tab', () => {
  const { ctx, strip, sessions } = agentStrip(['a'], 'a');
  const tab = tabsOf(strip)[0];
  assert.equal(
    tab.children.filter((c) => c.tag === 'button').length,
    2,
    'only the actions and close buttons',
  );
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentMountRibbon(__sess)`, ctx);
  const btn = sessions.a._ribbon.modelBtn;
  assert.equal(btn.getAttribute('aria-haspopup'), 'listbox');
  assert.equal(btn.getAttribute('aria-expanded'), 'false');
  assert.ok(sessions.a.container.children.includes(sessions.a._ribbon.el));
});

test('mounting the ribbon twice leaves one ribbon, and unmounting removes it', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentMountRibbon(__sess)`, ctx);
  const first = sessions.a._ribbon.el;
  vm.runInContext(`_genAgentMountRibbon(__sess)`, ctx);
  const ribbons = sessions.a.container.children.filter((c) => c.className.includes('gtp-ribbon'));
  assert.equal(ribbons.length, 1);
  assert.notEqual(ribbons[0], first);
  assert.ok(sessions.a.container.classList.contains('gtp-term--ribbon'));
  vm.runInContext(`_genAgentUnmountRibbon(__sess)`, ctx);
  assert.equal(sessions.a._ribbon, null);
  assert.equal(sessions.a.container.children.length, 0);
  assert.ok(!sessions.a.container.classList.contains('gtp-term--ribbon'));
});

test('a non-Claude terminal gets no ribbon', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  sessions.a.agent = 'codex';
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentMountRibbon(__sess)`, ctx);
  assert.ok(!sessions.a._ribbon);
  assert.equal(sessions.a.container.children.length, 0);
});

test('picking a model sends /model to the terminal and confirms when the CLI says so', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  const sent = [];
  sessions.a.ws = { readyState: 1, send: (d) => sent.push(JSON.parse(d)) };
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentPickModel(__sess, 'claude-opus-5-5');`, ctx);
  assert.deepEqual(sent, [{ type: 'input', data: '/model claude-opus-5-5\r' }]);
  assert.equal(sessions.a._modelPending, true);
  vm.runInContext(`_genAgentWatchModelOutput(__sess, 'noise\x1b[0m');`, ctx);
  assert.equal(sessions.a._modelPending, true, 'unrelated output does not confirm');
  vm.runInContext(`_genAgentWatchModelOutput(__sess, '\x1b[1mSet model to Opus 5.5\x1b[0m');`, ctx);
  assert.equal(sessions.a._modelPending, false);
  assert.equal(sessions.a._model, 'claude-opus-5-5');
  assert.equal(sessions.a._modelFailed, false);
});

test('a model change the CLI never confirms shows the failure on the ribbon', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  sessions.a.ws = { readyState: 1, send: () => {} };
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentMountRibbon(__sess)`, ctx);
  vm.runInContext(`_genAgentPickModel(__sess, 'claude-opus-5-5');`, ctx);
  vm.runInContext(`_genAgentFinishModelChange(__sess, false);`, ctx);
  assert.equal(sessions.a._modelPending, false);
  assert.equal(sessions.a._modelFailed, true);
  const full = sessions.a._ribbon.modelBtn.querySelector('.gtp-ribbon-name-full');
  assert.equal(full.textContent, "Couldn't change model. Try again.");
});

test('the confirmation Claude Code really paints (words placed by cursor column) still confirms', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  sessions.a.ws = { readyState: 1, send: () => {} };
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentPickModel(__sess, 'Claude-Haiku-5.5');`, ctx);
  const painted =
    '\x1b[3G\x1b[38;2;153;153;153m⎿\x1b[6G\x1b[39mSet\x1b[10Gmodel\x1b[16Gto\x1b[19G' +
    '\x1b[38;2;177;185;249mClaude-Haiku-5.5\x1b[39m and saved as your default';
  vm.runInContext(`_genAgentWatchModelOutput(__sess, ${JSON.stringify(painted)});`, ctx);
  assert.equal(sessions.a._modelPending, false);
  assert.equal(sessions.a._modelFailed, false);
  assert.equal(sessions.a._model, 'Claude-Haiku-5.5');
});

test('a confirmation followed by a long redraw in the same chunk still confirms', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  sessions.a.ws = { readyState: 1, send: () => {} };
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentPickModel(__sess, 'Claude-Sonnet-5-5');`, ctx);
  const painted =
    '\x1b[3G\x1b[38;2;153;153;153m⎿\x1b[6G\x1b[39mSet\x1b[10Gmodel\x1b[16Gto\x1b[19G' +
    '\x1b[38;2;177;185;249mClaude-Sonnet-5-5\x1b[39m and saved as your default for new sessions' +
    '\x1b[2K\x1b[1A'.repeat(120);
  assert.ok(painted.length > 900);
  vm.runInContext(`_genAgentWatchModelOutput(__sess, ${JSON.stringify(painted)});`, ctx);
  assert.equal(sessions.a._modelPending, false);
  assert.equal(sessions.a._modelFailed, false);
  assert.equal(sessions.a._model, 'Claude-Sonnet-5-5');
});

test('a model confirmation split across two output chunks still confirms', () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  sessions.a.ws = { readyState: 1, send: () => {} };
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentPickModel(__sess, 'claude-opus-5-5');`, ctx);
  vm.runInContext(`_genAgentWatchModelOutput(__sess, '\x1b[1mSet model');`, ctx);
  assert.equal(sessions.a._modelPending, true);
  vm.runInContext(`_genAgentWatchModelOutput(__sess, ' to Opus 5.5\x1b[0m');`, ctx);
  assert.equal(sessions.a._modelPending, false);
  assert.equal(sessions.a._model, 'claude-opus-5-5');
});

test('a keep-open request that fails leaves the switch off and says so in the ribbon', async () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  ctx.fetch = () => Promise.reject(new Error('network down'));
  ctx.AbortSignal = { timeout: () => undefined };
  ctx.__sess = sessions.a;
  vm.runInContext(`_genAgentMountRibbon(__sess)`, ctx);
  const kept = await vm.runInContext(`_genAgentSetKeepOpen(__sess, true)`, ctx);
  assert.equal(kept, false);
  assert.equal(sessions.a._keepOpen, false);
  assert.equal(sessions.a._keepFailed, true);
  const note = sessions.a._ribbon.el.querySelector('.gtp-ribbon-note');
  assert.equal(note.textContent, "Couldn't change Keep open. Try again.");
  assert.equal(sessions.a._ribbon.keepInput.checked, false);
});

test('a keep-open request that succeeds reports success and clears the failure', async () => {
  const { ctx, sessions } = agentStrip(['a'], 'a');
  sessions.a._keepFailed = true;
  ctx.fetch = () => Promise.resolve({ ok: true });
  ctx.AbortSignal = { timeout: () => undefined };
  ctx.__sess = sessions.a;
  const kept = await vm.runInContext(`_genAgentSetKeepOpen(__sess, true)`, ctx);
  assert.equal(kept, true);
  assert.equal(sessions.a._keepOpen, true);
  assert.equal(sessions.a._keepFailed, false);
});

test('re-rendering the agent strip keeps the selected state in step with the active session', () => {
  const { ctx, strip } = agentStrip(['a', 'b'], 'b');
  assert.deepEqual(sels(tabsOf(strip)), ['false', 'true']);
  vm.runInContext(`_genAgentTerminals['T'].activeId = 'a'; _genAgentRenderTabs('T');`, ctx);
  assert.deepEqual(sels(tabsOf(strip)), ['true', 'false']);
});

// ── The general terminal panel ──────────────────────────────────────────────────

function shellPanel(sessions = 3) {
  class FakeTerminal {
    constructor() {
      this.options = {};
    }
    loadAddon() {}
    open() {}
    attachCustomKeyEventHandler() {}
    onData() {}
    onResize() {}
    focus() {}
    dispose() {}
  }
  class FakeSocket {
    constructor() {
      this.readyState = 0;
    }
    close() {}
  }
  FakeSocket.OPEN = 1;
  const ctx = makeContext({
    Terminal: FakeTerminal,
    FitAddon: {
      FitAddon: class {
        fit() {}
      },
    },
    WebSocket: FakeSocket,
    location: { protocol: 'http:', host: 'x' },
    navigator: {},
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    ResizeObserver: class {
      observe() {}
    },
    innerWidth: 1200,
    innerHeight: 800,
  });
  vm.runInContext(read('terminal.js'), ctx);
  for (let i = 0; i < sessions; i += 1) ctx.GatorTerminal.newSession();
  const panel = ctx.document.getElementById('gator-terminal-panel');
  const row = panel.querySelector('.gtp-tabs');
  return { ctx, panel, row, strip: row.querySelector('.gtp-tabs-scroll') };
}

test('general terminal tabs carry tab semantics, panel links and a named tablist', () => {
  const { panel, strip } = shellPanel();
  assert.equal(strip.getAttribute('role'), 'tablist');
  assert.equal(strip.getAttribute('aria-label'), 'Terminal sessions');
  const tabs = tabsOf(strip);
  assert.equal(tabs.length, 3);
  assert.deepEqual(sels(tabs), ['false', 'false', 'true']);
  assert.deepEqual(tabindexes(tabs), ['-1', '-1', '0']);
  const panels = panel.querySelector('.gtp-terms').children;
  tabs.forEach((tab, i) => {
    assert.equal(panels[i].getAttribute('role'), 'tabpanel');
    assert.equal(tab.getAttribute('aria-controls'), panels[i].id);
    assert.equal(panels[i].getAttribute('aria-labelledby'), tab.id);
  });
});

test('general terminal tabs: Enter and Space select, arrows only move focus', () => {
  const { ctx, strip } = shellPanel();
  const [first, second] = tabsOf(strip);
  first.focus();
  first.press('ArrowRight');
  assert.equal(ctx.document.activeElement, second);
  assert.deepEqual(sels(tabsOf(strip)), ['false', 'false', 'true'], 'focus alone does not select');
  second.press(' ');
  assert.deepEqual(sels(tabsOf(strip)), ['false', 'true', 'false']);
  assert.deepEqual(tabindexes(tabsOf(strip)), ['-1', '0', '-1']);
  first.press('Enter');
  assert.deepEqual(sels(tabsOf(strip)), ['true', 'false', 'false']);
});

test('general terminal buttons have explicit names', () => {
  const { panel, row, strip } = shellPanel(1);
  assert.equal(
    tabsOf(strip)[0].querySelector('.gtp-tab-close').getAttribute('aria-label'),
    'Close shell 1',
  );
  // The + button is a sibling of the scrollable tab strip, not inside it (#155).
  assert.equal(row.querySelector('.gtp-tab-new').getAttribute('aria-label'), 'New terminal');
  assert.equal(
    panel.querySelector('#gtp-close').getAttribute('aria-label'),
    'Close terminal panel',
  );
  assert.equal(panel.querySelector('#gtp-layout').getAttribute('aria-label'), 'Switch layout');
  assert.equal(
    panel.querySelector('#gtp-fullscreen').getAttribute('aria-label'),
    'Toggle fullscreen',
  );
});

// ── Pop-out window: status line ─────────────────────────────────────────────────

test('the pop-out status line is a polite live region', () => {
  const html = read('terminal-popout.html');
  const tag = html.match(/<div id="status"[^>]*>/)[0];
  assert.match(tag, /role="status"/);
  assert.match(tag, /aria-live="polite"/);
});

test('the pop-out writes reconnect, ended and no-session messages to the live status element', () => {
  function run(search) {
    const status = new El(makeDocument(), 'div');
    const sockets = [];
    class FakeSocket {
      constructor() {
        this.readyState = 0;
        sockets.push(this);
      }
      send() {}
    }
    FakeSocket.OPEN = 1;
    const doc = status.doc;
    doc.getElementById = (id) => (id === 'status' ? status : new El(doc, 'div'));
    const timers = [];
    class FakeTerminal {
      constructor() {
        this.options = {};
        this.cols = 80;
        this.rows = 24;
      }
      loadAddon() {}
      open() {}
      write() {}
      reset() {}
      focus() {}
      onData() {}
    }
    const ctx = {
      document: doc,
      location: { search, protocol: 'http:', host: 'x' },
      URLSearchParams,
      WebSocket: FakeSocket,
      Terminal: FakeTerminal,
      FitAddon: {
        FitAddon: class {
          fit() {}
        },
      },
      fetch: () => Promise.resolve({ ok: false }),
      setTimeout: (fn) => timers.push(fn),
      addEventListener() {},
      console,
    };
    ctx.window = ctx;
    vm.runInNewContext(read('terminal-popout.js'), ctx);
    return { status, sockets };
  }

  assert.equal(run('').status.textContent, 'No session to show');

  const { status, sockets } = run('?session_id=s1');
  sockets[0].onopen();
  assert.equal(status.textContent, '');
  sockets[0].onclose();
  assert.equal(status.textContent, 'Reconnecting...');
  sockets[0].onopen();
  assert.equal(status.textContent, '', 'a successful reconnect clears the announcement');
  sockets[0].onmessage({ data: JSON.stringify({ type: 'exit', data: 'bye' }) });
  assert.equal(status.textContent, 'Session ended');
});
