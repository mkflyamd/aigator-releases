// Remote control eye popover: the setup states (not set up, replies off, blocked by admin, ended) and the
// first-run panel, drawn through a small fake DOM.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { viewModel, create } = require('../web/static/remote-header.js');

const HOUR = 3600;
const status = (over) => ({
  state: 'off',
  reason: null,
  channels: [
    { name: 'teams', enabled: true, armed: false, link: 'ok' },
    { name: 'slack', enabled: false, armed: false, link: 'checking' },
  ],
  armed_at: null,
  expires_at: null,
  now: 1000,
  needs_you: [],
  failed: [],
  held: [],
  activity: [],
  ...over,
});

// ── model ──
const SETUP_COPY = {
  not_set_up: 'Connect Teams or Slack to use Remote control.',
  replies_off: 'Replies to your own chat are off, so Gator could not answer you.',
  replies_blocked_admin: 'Your admin has turned off replies from chat.',
};
for (const [state, body] of Object.entries(SETUP_COPY)) {
  const vm = viewModel(status({ state, reason: 'server text' }), 0);
  assert.strictEqual(vm.setup.blocked, true, state);
  assert.strictEqual(vm.setup.body, body, state);
  assert.strictEqual(vm.setup.reason, null, state);
  assert.strictEqual(vm.dot, '', state);
  assert.strictEqual(vm.eye, 'off', state);
}
assert.deepStrictEqual(viewModel(status({ state: 'not_set_up' }), 0).setup.action, {
  kind: 'button',
  label: 'Open Settings > Remote',
});
assert.deepStrictEqual(viewModel(status({ state: 'replies_off' }), 0).setup.action, {
  kind: 'link',
  label: 'Turn on in Settings > Remote',
});
assert.strictEqual(viewModel(status({ state: 'replies_blocked_admin' }), 0).setup.action, null);

let vm = viewModel(
  status({ state: 'expired', reason: 'Remote control reached its 12 hour limit.' }),
  0,
);
assert.strictEqual(vm.setup.blocked, false);
assert.strictEqual(vm.setup.reason, 'Ended after 12 h');
vm = viewModel(status({ state: 'stopped_from_chat', reason: 'You stopped it.' }), 0);
assert.strictEqual(vm.setup.blocked, false);
assert.strictEqual(vm.setup.reason, 'Stopped from chat');

// plain off ignores the server's "Arm it in Settings" line and shows the normal copy
vm = viewModel(
  status({ state: 'off', reason: 'Remote control is not turned on. Arm it in Settings.' }),
  0,
);
assert.strictEqual(vm.setup.reason, null);
assert.strictEqual(vm.setup.blocked, false);
assert.strictEqual(vm.setup.body, null);
// a state with no setup copy of its own keeps the server's reason
vm = viewModel(status({ state: 'expiring', reason: 'The time is up.' }), 0);
assert.strictEqual(vm.setup.reason, 'The time is up.');
assert.strictEqual(vm.setup.body, null);
// no setup block while on
assert.strictEqual(viewModel(status({ state: 'on', expires_at: 1000 + 12 * HOUR }), 0).setup, null);

// ── DOM ──
const { makeDoc } = require('./fake_dom.js');

const flush = () => new Promise((resolve) => setImmediate(resolve));

function setup(
  current,
  { seen = false, refuseArm = null, rows = [], after, failAway = false, holdConfirm = false } = {},
) {
  let awayFails = failAway;
  let release = () => {};
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const doc = makeDoc();
  const calls = [];
  const posted = [];
  let chosen = null;
  const store = new Map(seen ? [['gator.remote-pill.sheet-seen', '1']] : []);
  const opened = [];
  let live = current;
  const env = {
    document: doc,
    fetch: async (url, init) => {
      calls.push((init && init.method) + ' ' + url);
      if (url.endsWith('/away/idle')) {
        const idle = rows.filter((r) => r.state === 'not_running');
        return { ok: true, json: async () => ({ sessions: idle }) };
      }
      if (url.endsWith('/away')) {
        if (awayFails) return { ok: false, json: async () => ({}) };
        if (init && init.method === 'POST') {
          if (holdConfirm) await gate;
          if (refuseArm) return { ok: false, json: async () => ({ detail: refuseArm }) };
          chosen = JSON.parse(init.body).session_ids;
          posted.push(chosen);
          live = status({ state: 'on', expires_at: 1000 + 12 * HOUR, channels: live.channels });
        }
        const away = {
          confirmed: chosen !== null,
          sessions: rows
            .filter((r) => r.state !== 'not_running')
            .map((r) => ({ ...r, chosen: !!chosen && chosen.includes(r.session_id) })),
          idle_count: rows.filter((r) => r.state === 'not_running').length,
        };
        const body = init && init.method === 'POST' ? { ...live, away } : away;
        return { ok: true, json: async () => body };
      }
      if (refuseArm && url.endsWith('/arm'))
        return { ok: false, json: async () => ({ detail: refuseArm }) };
      const next = url.endsWith('/arm')
        ? status({ state: 'on', expires_at: 1000 + 12 * HOUR, channels: live.channels })
        : live;
      return { ok: true, json: async () => next };
    },
    now: () => 0,
    clock: () => '9:41 AM',
    innerWidth: () => 1200,
    onResize() {},
    every() {},
    after,
    setBannerHeight() {},
    storage: { getItem: (k) => store.get(k) || null, setItem: (k, v) => store.set(k, v) },
    openSettings: (name) => opened.push(name),
  };
  const inst = create(env);
  const eye = inst.button();
  doc.body.append(eye);
  const tab = doc.createElement('button');
  tab.className = 'smodal-tab';
  tab.setAttribute('data-tab', 'remote');
  const tabEye = doc.createElement('svg');
  tabEye.className = 'gator-eye';
  tabEye.setAttribute('data-state', 'off');
  tab.append(tabEye);
  doc.body.append(tab);
  return {
    doc,
    inst,
    eye,
    tabEye,
    calls,
    posted,
    store,
    opened,
    tab,
    release: () => release(),
    failAway(v) {
      awayFails = v;
    },
    popover: () => inst._state().popover,
    setStatus(next) {
      live = next;
    },
    async open() {
      await inst.refresh();
      eye.click();
      await flush();
      return inst._state().popover;
    },
  };
}

const find = (node, selector) => node.querySelector(selector);
const confirmPicker = async (t) => {
  find(t.inst._state().popover, '.rc-pick .rc-btn-sm.pri').click();
  await flush();
};
const switchOf = (pop) => find(pop, '.rc-switch');
const key = (doc, name) =>
  doc.listeners.keydown.forEach((fn) => fn({ key: name, stopPropagation() {} }));
const posts = (t) => t.calls.filter((c) => c.startsWith('POST'));
const cancelOf = (pop) => find(pop, '.rc-pick .rc-pa .rc-link');
const openRow = {
  session_id: 'a1',
  project_id: 'Gator',
  name: 'Memory leak',
  state: 'open',
  preticked: true,
};
const running = (link, over) =>
  status({
    state: 'on',
    armed_at: 900,
    expires_at: 1000 + 12 * HOUR,
    channels: [{ name: 'teams', enabled: true, armed: true, link }],
    ...over,
  });

(async () => {
  // not set up: no switch, one secondary button that opens Settings > Remote
  {
    const t = setup(status({ state: 'not_set_up' }));
    const pop = await t.open();
    assert(pop.textContent.includes('Connect Teams or Slack to use Remote control.'));
    assert.strictEqual(switchOf(pop), null);
    assert.strictEqual(find(pop, '.rc-pick'), null);
    assert(find(pop, '.rc-hint'));
    const btn = find(pop, '.rc-pa .rc-btn-sm');
    assert.strictEqual(btn.textContent, 'Open Settings > Remote');
    assert(!btn.classList.contains('pri'));
    assert.strictEqual(pop.querySelectorAll('.rc-btn-sm.pri').length, 0);
    assert.strictEqual(t.doc.activeElement, btn);
    assert.deepStrictEqual(posts(t), []);
    btn.click();
    assert.deepStrictEqual(t.opened, ['remote']);
    assert.strictEqual(t.popover(), null);
  }

  // replies off: one reason line and a link, switch disabled
  {
    const t = setup(status({ state: 'replies_off' }));
    const pop = await t.open();
    assert(pop.textContent.includes('Replies to your own chat are off'));
    assert.strictEqual(switchOf(pop), null);
    const link = find(pop, '.rc-link');
    assert.strictEqual(link.textContent, 'Turn on in Settings > Remote');
    link.click();
    assert.deepStrictEqual(t.opened, ['remote']);
  }

  // admin block: a line, no action, no dot on the eye
  {
    const t = setup(status({ state: 'replies_blocked_admin' }));
    const pop = await t.open();
    assert(pop.textContent.includes('Your admin has turned off replies from chat.'));
    assert.strictEqual(switchOf(pop), null);
    assert.strictEqual(find(pop, '.rc-link'), null);
    assert.strictEqual(find(pop, '.rc-btn-sm'), null);
    assert.strictEqual(find(t.eye, '.rc-dot').className, 'rc-dot');
  }

  // ended and stopped from chat: the reason sits above the picker, which opens with the popover
  for (const [state, line] of [
    ['expired', 'Ended after 12 h'],
    ['stopped_from_chat', 'Stopped from chat'],
  ]) {
    const t = setup(status({ state }), { seen: true });
    const pop = await t.open();
    assert.deepStrictEqual(
      find(pop, '.rc-pick')
        .children.slice(0, 2)
        .map((c) => c.textContent),
      [line, 'Choose sessions'],
      state,
    );
    assert.strictEqual(switchOf(pop), null, state);
    assert.strictEqual(find(t.doc.body, '.rc-banner'), null, state);
    assert.deepStrictEqual(posts(t), [], state);
    await confirmPicker(t);
    assert(t.calls.includes('POST /api/remote/away'), state);
    assert(!t.calls.includes('POST /api/remote/arm'), state);
  }

  // off: the eye opens the picker, and the first time it says what Gator will not send on its own
  {
    const t = setup(status({ state: 'off' }), { rows: [openRow] });
    const pop = await t.open();
    assert.strictEqual(switchOf(pop), null, 'nothing to switch while off');
    const [intro, privacy] = find(pop, '.rc-pick').querySelectorAll('.rc-note');
    assert.strictEqual(
      intro.textContent,
      'Remote control is off. Tick the sessions you can reach from Teams or Slack.',
    );
    assert(privacy.textContent.includes('only in your own Teams and Slack chat'));
    assert(privacy.textContent.includes('stays a draft'));
    assert(privacy.classList.contains('w'), 'normal text colour');
    assert(find(pop, '.rc-hint'));
    assert.strictEqual(t.doc.activeElement, find(pop, '.rc-check'), 'never the Turn on button');
    assert.deepStrictEqual(posts(t), []);
    assert.strictEqual(t.store.size, 0, 'remembered only once Remote is on');
    await confirmPicker(t);
    assert.strictEqual(t.store.get('gator.remote-pill.sheet-seen'), '1');

    const again = setup(status({ state: 'off' }), { seen: true, rows: [openRow] });
    assert(!(await again.open()).textContent.includes('stays a draft'), 'first time only');
  }

  // Cancel and Esc close the popover, turn nothing on and give focus back to the eye
  for (const leave of [(t) => cancelOf(t.popover()).click(), (t) => key(t.doc, 'Escape')]) {
    const t = setup(status({ state: 'off' }));
    await t.open();
    leave(t);
    await flush();
    assert.strictEqual(t.popover(), null);
    assert.strictEqual(t.doc.activeElement, t.eye);
    assert.strictEqual(t.store.size, 0);
    assert.deepStrictEqual(posts(t), []);
  }

  // while the confirm is in flight both footer controls are off and focus stays in the popover
  {
    const t = setup(status({ state: 'off' }), { seen: true, rows: [openRow], holdConfirm: true });
    await t.open();
    const first = find(t.popover(), '.rc-pick .rc-btn-sm.pri');
    first.focus();
    first.click();
    const go = find(t.popover(), '.rc-pick .rc-btn-sm.pri');
    assert.strictEqual(go.textContent, 'Turning on…');
    assert.strictEqual(go.disabled, true);
    assert.strictEqual(cancelOf(t.popover()).disabled, true);
    assert.strictEqual(t.doc.activeElement, t.popover());
    go.click();
    t.release();
    await flush();
    assert.strictEqual(t.posted.length, 1);
    assert.strictEqual(find(t.popover(), '.rc-pick'), null);
  }

  // the list did not load: say that, offer Try again and Cancel only
  {
    const t = setup(status({ state: 'off' }), { seen: true, rows: [openRow], failAway: true });
    const pop = await t.open();
    assert.deepStrictEqual(
      find(pop, '.rc-pick').children.map((c) => c.textContent),
      ['Choose sessions', 'Could not load your sessions', 'That did not work. Try again', 'Cancel'],
    );
    assert(!pop.textContent.includes('Could not turn on'));
    assert.strictEqual(find(pop, '.rc-btn-sm'), null);
    assert.strictEqual(find(pop, '.rc-hint'), null);
    assert.strictEqual(t.doc.activeElement, find(pop, '.rc-retry'));
    t.failAway(false);
    find(pop, '.rc-retry').click();
    await flush();
    assert.strictEqual(t.doc.activeElement, find(t.popover(), '.rc-check'));
  }

  // turning off closes the popover, however it happened
  {
    const t = setup(running('ok'));
    const pop = await t.open();
    switchOf(pop).focus();
    t.setStatus(status({ state: 'off' }));
    switchOf(pop).click();
    await flush();
    assert(t.calls.includes('POST /api/remote/disarm'));
    assert.strictEqual(t.popover(), null);
    assert.strictEqual(t.doc.activeElement, t.eye);

    const stopped = setup(running('ok'));
    await stopped.open();
    const elsewhere = stopped.doc.createElement('textarea');
    stopped.doc.body.append(elsewhere);
    elsewhere.focus();
    stopped.setStatus(status({ state: 'stopped_from_chat' }));
    await stopped.inst.refresh();
    await flush();
    assert.strictEqual(stopped.popover(), null);
    assert.strictEqual(
      stopped.doc.activeElement,
      elsewhere,
      'focus is not taken from the composer',
    );
  }

  // nothing answered yet: a quiet "Connecting…", no warning colours, the eye still asleep
  {
    const t = setup(running('checking'));
    const pop = await t.open();
    assert.strictEqual(find(pop, '.rc-pst').textContent, 'Connecting…');
    assert(!find(pop, '.rc-pst .rc-sdot').classList.contains('wait'));
    assert(!pop.textContent.includes('Checking'));
    assert.strictEqual(pop.dataset.t, undefined);
    assert.strictEqual(pop.dataset.bar, 'quiet');
    assert.strictEqual(switchOf(pop).getAttribute('aria-checked'), 'true');
    assert.strictEqual(t.eye.querySelector('.gator-eye').getAttribute('data-state'), 'off');
    assert.strictEqual(find(t.eye, '.rc-dot').className, 'rc-dot');
    const css = fs.readFileSync(path.join(__dirname, '../web/static/remote-header.css'), 'utf8');
    assert(/\.rc-pop\[data-bar='quiet'\] \.rc-bar i \{\s*background: var\(--border2\);/.test(css));
  }

  // the popover names sessions as the window does, never by the id typed in chat
  for (const [over, text] of [
    [
      { needs_you: [{ id: 'a', short: 'peer-2c1851b3', name: 'Memory leak', waited: 120 }] },
      'Memory leak has waited 2 min',
    ],
    [
      { failed: [{ id: 'f', short: 'peer-2c1851b3', name: 'Memory leak' }] },
      'Memory leak could not be woken',
    ],
  ]) {
    const t = setup(running('ok', over));
    const pop = await t.open();
    assert(pop.textContent.includes(text), text);
    assert(!t.doc.body.textContent.includes('peer-'), text);
  }

  // the Settings > Remote tab eye follows the state
  {
    const t = setup(status({ state: 'off' }));
    await t.inst.refresh();
    assert.strictEqual(t.tabEye.getAttribute('data-state'), 'off');
    const on = status({ state: 'on', expires_at: 1000 + 12 * HOUR });
    const live = setup(on);
    await live.inst.refresh();
    assert.strictEqual(live.tabEye.getAttribute('data-state'), 'on');
  }

  // the Settings > Remote tab carries the 16px eye in place of the arrow glyph
  {
    const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'index.html'), 'utf8');
    const tab = html.match(/<button class="smodal-tab" data-tab="remote">[\s\S]*?<\/button>/)[0];
    assert(tab.includes('class="gator-eye"'));
    assert(/width="16"\s+height="16"/.test(tab));
    assert(tab.includes('aria-hidden="true"'));
    assert(!tab.includes('⇄'));
    assert(tab.includes('Remote control'));
  }

  // window running while replies are blocked: the eye shows on, and the switch still turns it off
  for (const [state, text, link, headline] of [
    [
      'replies_off',
      'Replies in your own chat are off, so Gator cannot answer you.',
      true,
      'On, replies off',
    ],
    [
      'replies_blocked_admin',
      'Your admin has turned off replies from chat.',
      false,
      'On, blocked by admin',
    ],
  ]) {
    const running = status({
      state,
      blocked_by: state,
      armed_at: 900,
      expires_at: 1000 + 12 * HOUR,
      channels: [
        { name: 'teams', enabled: true, armed: true, link: 'ok' },
        { name: 'slack', enabled: false, armed: false, link: 'checking' },
      ],
    });
    const model = viewModel(running, 0);
    assert.strictEqual(model.live, true, state);
    assert.strictEqual(model.eye, 'on', state);
    assert.strictEqual(model.dot, 'warn', state);
    assert(model.tip.startsWith('Remote control: Needs attention, '), state);
    const t = setup(running);
    const pop = await t.open();
    assert.strictEqual(t.eye.querySelector('.gator-eye').getAttribute('data-state'), 'on', state);
    assert.strictEqual(switchOf(pop).getAttribute('aria-checked'), 'true', state);
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), null, state);
    assert(pop.textContent.includes(text), state);
    assert.deepStrictEqual(model.headline, ['wait', headline], state);
    const line = find(pop, '.rc-pst');
    assert.strictEqual(line.textContent, headline, state);
    assert(find(line, '.rc-sdot').classList.contains('wait'), state);
    assert.strictEqual(pop.dataset.bar, 'ok', state);
    assert.strictEqual(!!find(pop, '.rc-link'), link, state);
    switchOf(pop).click();
    await flush();
    assert(t.calls.includes('POST /api/remote/disarm'), state);
    assert(!t.calls.includes('POST /api/remote/arm'), state);
  }

  // a channel armed with no armed_at still counts as running
  assert.strictEqual(
    viewModel(
      status({
        state: 'replies_off',
        channels: [{ name: 'teams', enabled: true, armed: true, link: 'ok' }],
      }),
      0,
    ).live,
    true,
  );

  // a window that ended while replies are off or blocked: blocked wins, the end reason stays
  for (const [blockedBy, body] of [
    ['replies_off', 'Replies to your own chat are off'],
    ['replies_blocked_admin', 'Your admin has turned off replies from chat.'],
  ]) {
    const ended = status({ state: 'expired', blocked_by: blockedBy });
    assert.strictEqual(viewModel(ended, 0).setup.blocked, true, blockedBy);
    const t = setup(ended);
    const pop = await t.open();
    assert.strictEqual(switchOf(pop), null, blockedBy);
    assert.strictEqual(find(pop, '.rc-pick'), null, blockedBy);
    assert(pop.textContent.includes('Ended after 12 h'), blockedBy);
    assert(pop.textContent.includes(body), blockedBy);
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
      blockedBy,
    );
  }
  // no policy block: the ended window can start again
  assert.strictEqual(
    viewModel(status({ state: 'expired', blocked_by: null }), 0).setup.blocked,
    false,
  );

  // a refused arm leads with "Could not turn on", and the Settings words are a link to Settings > Remote
  {
    const t = setup(status({ state: 'off' }), {
      refuseArm: 'Replies to your own chat are off. Turn them on in Settings first.',
    });
    await t.open();
    await confirmPicker(t);
    assert.strictEqual(t.store.size, 0, 'the first run is not remembered');
    const open = t.inst._state().popover;
    const [lead, reason] = open.querySelectorAll('.rc-note');
    assert.strictEqual(lead.textContent, 'Could not turn on');
    assert(lead.classList.contains('w'));
    assert(reason.textContent.startsWith('Replies to your own chat are off. Turn them on in '));
    const link = find(reason, '.rc-link');
    assert.strictEqual(link.textContent, 'Settings');
    link.click();
    assert.deepStrictEqual(t.opened, ['remote']);
    assert.strictEqual(t.doc.activeElement, t.tab);
    assert.strictEqual(t.inst._state().popover, null);
    // a reason without Settings in it is plain text
    const plain = setup(status({ state: 'off' }), { seen: true, refuseArm: 'Try again later.' });
    await plain.open();
    await confirmPicker(plain);
    assert.deepStrictEqual(
      plain.inst
        ._state()
        .popover.querySelectorAll('.rc-link')
        .map((b) => b.textContent),
      ['Cancel'],
    );
  }

  // a block that arrives while choosing takes over; lifting it brings the picker back
  for (const first of ['off', 'replies_off']) {
    const blocked = status({ state: 'replies_off', blocked_by: 'replies_off' });
    const t = setup(first === 'off' ? status({ state: 'off' }) : blocked);
    await t.open();
    t.setStatus(blocked);
    await t.inst.refresh();
    assert.strictEqual(find(t.popover(), '.rc-pick'), null, first);
    assert(t.popover().textContent.includes('Replies to your own chat are off'), first);
    t.setStatus(status({ state: 'off' }));
    await t.inst.refresh();
    await flush();
    assert(find(t.popover(), '.rc-pick'), first);
  }

  // opening Settings from the popover leaves focus on the Remote tab, not nowhere
  {
    const t = setup(status({ state: 'not_set_up' }));
    const pop = await t.open();
    find(pop, '.rc-pa .rc-btn-sm').click();
    assert.deepStrictEqual(t.opened, ['remote']);
    assert.strictEqual(t.doc.activeElement, t.tab);
  }

  // a signed-out chat has a "Sign in" link to Settings > Apps, and no hint line under a running window
  {
    const t = setup(
      status({
        state: 'connection_failed',
        reason: 'Messages from chat are not reaching this computer.',
        armed_at: 900,
        expires_at: 1000 + 12 * HOUR,
        channels: [{ name: 'teams', enabled: true, armed: true, link: 'signed_out' }],
      }),
    );
    const pop = await t.open();
    assert(pop.textContent.includes('Signed out · Sign in'));
    assert.strictEqual(pop.dataset.t, 'warn');
    assert.strictEqual(find(pop, '.rc-hint'), null);
    find(pop, '.rc-chs .rc-link').click();
    assert.deepStrictEqual(t.opened, ['integrations']);
    assert.strictEqual(t.inst._state().popover, null);
  }

  // while nothing has answered, look again in a few seconds, one timer at a time
  {
    const waiting = [];
    const t = setup(running('checking'), { after: (fn, ms) => waiting.push([fn, ms]) });
    await t.inst.refresh();
    await t.inst.refresh();
    assert.deepStrictEqual(
      waiting.map(([, ms]) => ms),
      [3000],
    );
    t.setStatus(running('ok'));
    waiting.pop()[0]();
    await flush();
    assert.strictEqual(waiting.length, 0);
    assert.strictEqual(t.inst.viewModel().key, 'on');
  }

  console.log('remote_header_states ok');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
