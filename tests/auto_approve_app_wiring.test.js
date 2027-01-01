// How the chat page uses auto approve: what reaches the model, how each card counts down, what stays behind.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const STATIC = path.join(__dirname, '..', 'web', 'static');
const read = (name) => fs.readFileSync(path.join(STATIC, name), 'utf8').replace(/\r\n/g, '\n');
const APP = read('app.js');
const HTML = read('index.html');

// The source of one top-level function, up to the closing brace in column 0.
function source(name) {
  const found = APP.match(new RegExp(`^(async )?function ${name}\\([\\s\\S]*?^}`, 'm'));
  assert.ok(found, `${name} is in app.js`);
  return found[0];
}

// Runs top-level functions of app.js against recorded stand-ins for everything around them.
function load(names, scope = {}) {
  const log = [];
  const counting = new Map(); // card id -> { tabId, data, approve }
  const posts = [];
  const reply = { status: 200, body: { ok: true } };
  const record =
    (name) =>
    (...args) =>
      log.push([name, ...args]);
  const ctx = {
    console,
    window: {
      __CSRF_TOKEN__: 'aigator-fake-api-key',
      GatorAutoApprove: {
        countdown: (cardId, tabId, data, approve) => {
          counting.set(cardId, { tabId, data, approve });
          return true;
        },
        isCounting: (cardId) => counting.has(cardId),
        cancel: record('cancel'),
        take: () => [],
      },
    },
    fetch: async (url, init = {}) => {
      posts.push({ url, body: init.body ? JSON.parse(init.body) : undefined });
      return {
        ok: reply.status < 300,
        status: reply.status,
        json: async () => reply.body,
      };
    },
    _activeTabId: 'here',
    _pendingTabCards: new Map(),
    _pendingSandboxCards: new Map(),
    _pendingSandboxFollowUps: new Map(),
    _expireConfirmCardById: record('expired'),
    _renderQueue: record('renderQueue'),
    _queueDrain: record('drain'),
    _showConnectivityToast: record('toast'),
    _markTabNeedsAttention: record('attention'),
    _sendSandboxFollowUp: async (tabId, text) => {
      log.push(['followUp', tabId, text]);
    },
    ...scope,
  };
  vm.createContext(ctx);
  vm.runInContext(names.map(source).join('\n'), ctx);
  return { ctx, log, counting, posts, reply, did: (name) => log.filter((l) => l[0] === name) };
}

const CARDS = [
  '_confirmReplyExpired',
  '_postConfirm',
  '_resolveTabCard',
  '_expireTabCard',
  '_autoApproveBrowserConfirm',
  '_autoApproveFailover',
];

test('a counted-down browser card posts its scope and leaves the tab', async () => {
  const p = load(CARDS);
  p.ctx._pendingTabCards.set('there', new Map([['c1', {}]]));
  p.ctx._autoApproveBrowserConfirm({ confirm_id: 'c1' }, 'there');
  assert.equal(await p.counting.get('c1').approve('once'), true);
  assert.deepEqual(p.posts, [
    { url: '/api/browser/confirm/c1', body: { scope: 'once', countdown: true } },
  ]);
  assert.equal(p.ctx._pendingTabCards.get('there').has('c1'), false);
});

test('a browser card the server no longer holds is shown expired', async () => {
  const p = load(CARDS);
  p.ctx._pendingTabCards.set('here', new Map([['c1', {}]]));
  p.reply.body = { ok: false, expired: true };
  p.ctx._autoApproveBrowserConfirm({ confirm_id: 'c1' }, 'here');
  assert.equal(await p.counting.get('c1').approve('once'), false);
  assert.equal(p.ctx._pendingTabCards.get('here').get('c1').expired, true);
  assert.deepEqual(p.did('expired'), [['expired', 'c1']]);
});

test('a counted-down model switch posts to the failover route', async () => {
  const p = load(CARDS);
  p.ctx._pendingTabCards.set('here', new Map([['failover:f1', {}]]));
  p.ctx._autoApproveFailover({ consent_id: 'f1' }, 'here');
  assert.equal(await p.counting.get('failover:f1').approve('tab'), true);
  assert.deepEqual(p.posts, [
    { url: '/api/failover/confirm/f1', body: { scope: 'tab', countdown: true } },
  ]);
  assert.equal(p.ctx._pendingTabCards.get('here').size, 0);
});

const SANDBOX = [
  '_sandboxFollowUpText',
  '_postSandboxAnswer',
  '_holdSandboxFollowUp',
  '_autoApproveSandbox',
];
const request = (extra) => ({
  request_id: 'r1',
  context_id: 'ctx',
  tool: 'run_shell',
  ...extra,
});

function sandbox(tabId, scope) {
  const p = load(SANDBOX, scope);
  p.ctx._pendingSandboxCards.set(tabId, new Map([['r1', {}]]));
  p.ctx._autoApproveSandbox(request(), tabId);
  return p;
}

test('a counted-down sandbox request is approved and the chat goes on', async () => {
  const p = sandbox('here');
  assert.equal(await p.counting.get('sandbox:r1').approve('tab'), true);
  assert.deepEqual(p.posts, [
    {
      url: '/api/sandbox/requests/r1/approve',
      body: { context_id: 'ctx', scope: 'tab', countdown: true },
    },
  ]);
  assert.equal(p.ctx._pendingSandboxCards.get('here').size, 0);
  assert.match(p.did('followUp')[0][2], /Approved .* request r1/);
});

test('approved off screen, the chat goes on when its tab is opened', async () => {
  const p = sandbox('there');
  await p.counting.get('sandbox:r1').approve('once');
  assert.equal(p.did('followUp').length, 0);
  assert.match(p.ctx._pendingSandboxFollowUps.get('there'), /request r1/);
});

test('a sandbox request the server dropped stops holding the queue', async () => {
  const p = sandbox('here');
  p.reply.status = 404;
  assert.equal(await p.counting.get('sandbox:r1').approve('tab'), false);
  assert.equal(p.ctx._pendingSandboxCards.get('here').size, 0);
  assert.equal(p.did('drain').length, 1);
  assert.equal(p.did('followUp').length, 0);
});

test('a command for the host is never counted down', () => {
  const p = load(SANDBOX);
  p.ctx._autoApproveSandbox(request({ tool: 'run_on_host' }), 'here');
  assert.equal(p.counting.size, 0);
});

test('a card that is counting down raises no "needs your approval" notice', () => {
  const p = load(['_routeCardToTab']);
  p.counting.set('c1', {});
  p.ctx._routeCardToTab('there', 'c1', () => {});
  p.ctx._routeCardToTab('there', 'c2', () => {});
  assert.equal(p.did('attention').length, 1);
});

test('a card that is answered or expires stops counting', () => {
  const p = load(['_resolveTabCard', '_expireTabCard']);
  p.ctx._resolveTabCard('here', 'c1');
  p.ctx._expireTabCard('here', 'c2');
  assert.deepEqual(p.did('cancel'), [
    ['cancel', 'c1'],
    ['cancel', 'c2'],
  ]);
});

test('every card starts counting when it arrives, drawn or not', () => {
  const after = (start, call) => {
    const at = APP.indexOf(start);
    assert.ok(at > 0, start);
    assert.ok(APP.slice(at, at + 400).includes(call), call);
  };
  after('} else if (msg.browser_confirm) {', '_autoApproveBrowserConfirm(_confirm, requestTabId)');
  after('} else if (msg.failover_confirm) {', '_autoApproveFailover(_failover, requestTabId)');
  after(
    '} else if (msg.sandbox_approval) {',
    '_autoApproveSandbox(msg.sandbox_approval, requestTabId)',
  );
  assert.match(APP, /GatorAutoApprove\?\.countdown\(\s*_permCardId,\s*requestTabId,\s*msg,/);
});

test('every card draws its countdown and does not move focus to it', () => {
  ['_showBrowserConfirmCard', '_showFailoverConfirmCard', '_showSandboxApproval'].forEach((name) =>
    assert.match(source(name), /GatorAutoApprove\?\.attach\(/, name),
  );
  assert.match(source('_renderPermissionCard'), /GatorAutoApprove\?\.attach\(/);
  ['_showBrowserConfirmCard', '_showSandboxApproval'].forEach((name) =>
    assert.match(source(name), /if \(!counting\)[\s\S]{0,40}_focusApprovalButton/, name),
  );
});

test('every approval card can say why it is not counting down', () => {
  [
    '_showBrowserConfirmCard',
    '_showFailoverConfirmCard',
    '_showSandboxApproval',
    '_renderPermissionCard',
  ].forEach((name) => assert.match(source(name), /GatorAutoApprove\?\.note\(/, name));
});

test('stopping or closing a chat ends its countdowns', () => {
  assert.match(
    APP,
    /const _onStop = \(\) => \{[\s\S]{0,300}GatorAutoApprove\?\.stop\(requestTabId\)/,
  );
  assert.match(source('closeTab'), /GatorAutoApprove\?\.forgetTab\(tabId\)/);
});

test('a send from a chat that is not on screen leaves the status of the one that is', () => {
  assert.match(
    APP,
    /if \(_activeTabId === requestTabId\) setStatus\('busy'\);\n    prose\.innerHTML/,
  );
});

test('the auto-approved list on a reply is never sent to the model', () => {
  const poison = APP.match(/^const _SLACK_POISON =[\s\S]*?;$/m)[0];
  const sanitize = vm.runInNewContext(`${poison}\n${source('_sanitizeHistory')}\n_sanitizeHistory`);
  const sent = sanitize([
    { role: 'user', content: 'hi' },
    { role: 'assistant', content: 'done', autoApproved: ['Python'] },
    { role: 'assistant', content: 'reconnect Slack.', autoApproved: ['Python'] },
  ]);
  assert.equal(
    sent.some((m) => 'autoApproved' in m),
    false,
  );
  assert.equal(sent[1].content, 'done');
});

test('approvals this turn join the list under the reply', () => {
  const p = load(['_listAutoApproved']);
  p.ctx.window.GatorAutoApprove.take = () => ['Run commands'];
  const labels = new Set(['Python']);
  assert.deepEqual([...p.ctx._listAutoApproved('here', labels)], ['Python', 'Run commands']);
});

test('approved steps are tagged, listed under the reply, saved and drawn again', () => {
  assert.doesNotMatch(APP, /msg\.auto_approved/);
  assert.match(APP, /GatorAutoApprove\?\.wasApproved\(tc\.callId\)/);
  assert.match(APP, /class="aa-tag"[^>]*>Auto-approved</);
  assert.equal(APP.match(/_appendAutoApprovedLine\(bubble, m\.autoApproved\)/g)?.length, 2);
  assert.equal(APP.match(/_appendAutoApprovedLine\(prose, _listAutoApproved\(/g)?.length, 3);
  assert.equal(APP.match(/\.push\(_replyEntry\(\)\)/g)?.length, 2);
});

test('the switch sits in the composer, not in the model menu or a strip', () => {
  const guide = HTML.slice(HTML.indexOf('class="input-guide"'));
  assert.ok(guide.indexOf('id="aa-mode"') > 0);
  assert.ok(guide.indexOf('id="aa-mode"') < guide.indexOf('class="guide-controls"'));
  assert.doesNotMatch(HTML, /id="aa-menu"|id="aa-strip"/);
});

test('the page has every element the script looks up, and loads it before app.js', () => {
  const ids = [...read('auto_approve.js').matchAll(/\$\('(aa-[a-z-]+)'\)/g)].map((m) => m[1]);
  assert.ok(new Set(ids).size > 7);
  new Set(ids).forEach((id) => assert.ok(HTML.includes(`id="${id}"`), id));
  const script = HTML.indexOf('/static/auto_approve.js');
  assert.ok(script > 0 && script < HTML.indexOf('/static/app.js'));
});

test('the app starts the script, with no tab dot and nothing in the model menu', () => {
  assert.match(APP, /GatorAutoApprove\?\.init\(\{[\s\S]{0,600}suggesting:/);
  assert.match(source('_renderTabBar'), /GatorAutoApprove\?\.render\(\)/);
  assert.doesNotMatch(APP, /GatorAutoApprove\?\.isOn/);
  assert.equal(APP.match(/GatorAutoApprove\?\.reopen\(\)/g)?.length, 1);
});

// Runs one inline block of the send handler against a reply that only records what is in it.
function replyAfter(pattern, scope) {
  const block = APP.match(pattern);
  assert.ok(block, String(pattern));
  const prose = {
    children: [],
    set innerHTML(html) {
      this.children = [{ html }];
    },
    appendChild(node) {
      this.children.push(node);
    },
    replaceChildren(...nodes) {
      this.children = nodes;
    },
    querySelector: () => null,
  };
  vm.runInNewContext(
    `${source('_appendAutoApprovedLine')}\n${source('_listAutoApproved')}\n${block[0]}`,
    {
      window: {
        GatorAutoApprove: {
          take: () => [],
          savedLine: (labels) => (labels.length ? `Auto-approved: ${labels.join(', ')}` : ''),
        },
      },
      document: { createElement: () => ({ style: {} }) },
      escapeHtml: (text) => text,
      autoLabels: new Set(['Python']),
      requestTabId: 'here',
      full: '',
      prose,
      ...scope,
    },
  );
  return prose.children.map((node) => node.textContent ?? node.html);
}

test('stopping before any text keeps the list of what already ran', () => {
  const shown = replyAfter(/^    if \(_userStopped && !full\) \{[\s\S]*?^    \}$/m, {
    _userStopped: true,
  });
  assert.deepEqual([...shown], ['Generation stopped.', 'Auto-approved: Python']);
});

test('a failed turn keeps the list of what already ran', () => {
  const shown = replyAfter(
    /^      if \(err\.name === 'AbortError'\) \{\n        \/\/ User[\s\S]*?^      \}$/m,
    {
      err: new Error('Stream connection failed'),
    },
  );
  assert.equal(shown.at(-1), 'Auto-approved: Python');
});

test('only a countdown tells the server that no click was made', async () => {
  const p = load(CARDS);
  p.ctx._autoApproveBrowserConfirm({ confirm_id: 'c1' }, 'here');
  await p.counting.get('c1').approve('once', true);
  p.ctx._autoApproveFailover({ consent_id: 'f1' }, 'here');
  await p.counting.get('failover:f1').approve('tab', true);
  assert.deepEqual(
    p.posts.map((post) => post.body.countdown),
    [false, false],
  );
  assert.match(APP, /JSON\.stringify\(\{ approval_id: msg\.approval_id, scope, countdown \}\)/);
  assert.match(APP, /await _grantPermission\(scope, !byHand\)/);
  assert.match(APP, /const grant = await _grantPermission\(scope\);/);
});

test('a switch that failed is said where it can be seen', () => {
  const init = APP.slice(APP.indexOf('window.GatorAutoApprove?.init({'));
  assert.match(init, /notify: \(text\) => _showConnectivityToast\(text, 'error'\)/);
});

test('a sandbox card pressed by hand is not sent as a countdown', async () => {
  const p = sandbox('here');
  await p.counting.get('sandbox:r1').approve('once', true);
  assert.deepEqual(p.posts[0].body, { context_id: 'ctx', scope: 'once' });
});

test('two requests approved off screen both reach the model', async () => {
  const p = sandbox('there');
  p.ctx._autoApproveSandbox(request({ request_id: 'r2' }), 'there');
  await p.counting.get('sandbox:r1').approve('once');
  await p.counting.get('sandbox:r2').approve('once');
  const held = p.ctx._pendingSandboxFollowUps.get('there');
  assert.match(held, /request r1/);
  assert.match(held, /request r2/);
});

function closing() {
  const forgot = [];
  let confirm;
  const p = load(['closeTab'], {
    _tabs: [{ id: 'here', title: 'Chat' }],
    _loadTabHistory: () => [{ role: 'user', content: 'hi' }],
    _showConfirmModal: (title, text, label, onYes) => (confirm = onYes),
    _inflightRequests: new Map(),
    _chatTaskIds: new Map(),
    _runsByTab: new Map(),
    _runsWatchStop() {},
    _queuePurgeTab() {},
    _tabPins: new Map(),
    localStorage: { removeItem() {} },
    document: { querySelector: () => null },
    createTab() {},
  });
  p.ctx.window.GatorAutoApprove.forgetTab = (tabId) => forgot.push(tabId);
  p.ctx.closeTab('here');
  return { forgot, confirm: () => confirm() };
}

test('cancelling "Close tab" keeps the chat\'s Ask first', () => {
  assert.deepEqual(closing().forgot, []);
});

test('closing the tab forgets its mode', () => {
  const tab = closing();
  tab.confirm();
  assert.deepEqual(tab.forgot, ['here']);
});

test('a counted-down permission card sends the saved request exactly once', async () => {
  const block = APP.match(
    /^ +const _permCardId = `permission:[\s\S]*?^ +window\.GatorAutoApprove\?\.countdown\([\s\S]*?^ +\);$/m,
  );
  assert.ok(block);
  const sent = [];
  let approve;
  vm.runInNewContext(block[0], {
    window: {
      GatorAutoApprove: {
        countdown: (cardId, tabId, data, callback) => (approve = callback),
      },
    },
    fetch: async () => ({ ok: true }),
    msg: { approval_id: 'a1' },
    requestTabId: 'here',
    _permissionResendPayload: { message: 'hi' },
    _resolveTabCard() {},
    _renderQueue() {},
    doSend: (payload) => sent.push(payload),
  });
  assert.equal(await approve('tab', false), true);
  await approve('tab', false);
  assert.deepEqual(sent, [{ message: 'hi' }]);
});

test('a permission card whose grant is refused sends nothing', async () => {
  const block = APP.match(
    /^ +const _permCardId = `permission:[\s\S]*?^ +window\.GatorAutoApprove\?\.countdown\([\s\S]*?^ +\);$/m,
  );
  const sent = [];
  let approve;
  vm.runInNewContext(block[0], {
    window: {
      GatorAutoApprove: {
        countdown: (cardId, tabId, data, callback) => (approve = callback),
      },
    },
    fetch: async () => ({ ok: false }),
    msg: { approval_id: 'a1' },
    requestTabId: 'here',
    _permissionResendPayload: { message: 'hi' },
    _resolveTabCard() {},
    _renderQueue() {},
    doSend: (payload) => sent.push(payload),
  });
  assert.equal(await approve('tab', false), false);
  assert.deepEqual(sent, []);
});

test('the fallback Allow button is the "once" button, so a countdown does not add a second', () => {
  assert.match(source('_showBrowserConfirmCard'), /dataset\.scope = 'once'/);
});

test('a fork keeps the mode of the chat it came from', () => {
  assert.match(APP, /GatorAutoApprove\?\.copyMode\(sourceTabId, tab\.id\)/);
});
