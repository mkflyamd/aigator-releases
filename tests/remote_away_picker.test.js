// Remote control away list: the picker that turns Remote on, and the same list after Confirm, drawn through
// a small fake DOM.
const assert = require('assert');
const { create } = require('../web/static/remote-header.js');
const { makeDoc } = require('./fake_dom.js');

const HOUR = 3600;
const status = (over) => ({
  state: 'off',
  reason: null,
  channels: [
    { name: 'teams', enabled: true, armed: false },
    { name: 'slack', enabled: false, armed: false },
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
const row = (id, name, state, over) => ({
  session_id: id,
  agent: 'claude',
  project_id: 'Gator',
  name,
  state,
  mode: 'default',
  warning: '',
  preticked: state === 'open' || state === 'asleep',
  chosen: false,
  new: false,
  ...over,
});

const flush = () => new Promise((resolve) => setImmediate(resolve));
const find = (node, selector) => node.querySelector(selector);
const key = (doc, name) =>
  doc.listeners.keydown.forEach((fn) => fn({ key: name, stopPropagation() {} }));

function setup(initialRows) {
  const doc = makeDoc();
  const calls = [];
  const posted = [];
  let rows = initialRows;
  let chosen = null;
  let live = status({ state: 'off' });
  const env = {
    document: doc,
    fetch: async (url, init) => {
      const method = (init && init.method) || 'GET';
      calls.push(method + ' ' + url);
      if (url.endsWith('/away')) {
        if (method === 'POST') {
          chosen = JSON.parse(init.body).session_ids;
          posted.push(chosen);
          live = status({
            state: 'on',
            expires_at: 1000 + 12 * HOUR,
            channels: [
              { name: 'teams', enabled: true, armed: true },
              { name: 'slack', enabled: false, armed: false },
            ],
          });
        }
        const away = {
          confirmed: chosen !== null,
          sessions: rows.map((r) => ({ ...r, chosen: !!chosen && chosen.includes(r.session_id) })),
        };
        const body = init && init.method === 'POST' ? { ...live, away } : away;
        return { ok: true, json: async () => body };
      }
      return { ok: true, json: async () => live };
    },
    now: () => 0,
    clock: () => '9:41 AM',
    innerWidth: () => 1200,
    onResize() {},
    every() {},
    setBannerHeight() {},
    storage: { getItem: () => '1', setItem() {} },
    openSettings() {},
  };
  const inst = create(env);
  const eye = inst.button();
  doc.body.append(eye);
  return {
    doc,
    inst,
    eye,
    calls,
    posted,
    setRows(next) {
      rows = next;
    },
    popover: () => inst._state().popover,
    async open() {
      await inst.refresh();
      eye.click();
      await flush();
    },
    async startPicking() {
      await this.open();
      find(this.popover(), '.rc-switch').click();
      await flush();
    },
  };
}

const rowsIn = (node) => node.querySelectorAll('.rc-arow');
const names = (node) => rowsIn(node).map((r) => find(r, '.rc-ainfo b').textContent);
const checkOf = (r) => find(r, '.rc-check');
const ticked = (node) => rowsIn(node).filter((r) => checkOf(r).getAttribute('aria-checked') === 'true');
const confirmButton = (t) => find(t.popover(), '.rc-pick .rc-btn-sm.pri');
const rowNamed = (node, name) =>
  rowsIn(node).find((r) => find(r, '.rc-ainfo b').textContent === name);

(async () => {
  // the switch opens the picker: nothing is armed, the eye is amber, asking sessions are ticked
  {
    const t = setup([
      row('a1', 'Memory leak', 'open'),
      row('a2', 'Design Head', 'asleep', { project_id: 'Site' }),
      row('a3', 'Wild one', 'open', {
        mode: 'bypassPermissions',
        warning: 'Chat messages could make it act on its own.',
        preticked: false,
      }),
      row('a4', 'Edits one', 'open', {
        mode: 'acceptEdits',
        warning: 'Chat messages could make it change files on its own.',
        preticked: false,
      }),
    ]);
    await t.startPicking();
    assert(find(t.popover(), '.rc-pick'), 'picker is showing');
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
      'nothing is turned on yet',
    );
    assert.strictEqual(find(t.eye, '.gator-eye').getAttribute('data-state'), 'warn');
    assert.strictEqual(find(t.eye, '.rc-tip').textContent, 'Remote control: Pick sessions to start');
    assert(t.popover().textContent.includes('Pick sessions to start'));
    assert.strictEqual(find(t.popover(), '.rc-switch').getAttribute('aria-checked'), 'false');

    assert.deepStrictEqual(names(t.popover()), ['Memory leak', 'Design Head', 'Wild one', 'Edits one']);
    assert.deepStrictEqual(
      ticked(t.popover()).map((r) => find(r, '.rc-ainfo b').textContent),
      ['Memory leak', 'Design Head'],
    );
    assert.strictEqual(find(rowNamed(t.popover(), 'Design Head'), '.rc-aproj').textContent, 'Site');
    assert(rowNamed(t.popover(), 'Memory leak').textContent.includes('Open'));
    assert(rowNamed(t.popover(), 'Design Head').textContent.includes('Asleep, will wake'));
    assert.strictEqual(
      find(rowNamed(t.popover(), 'Wild one'), '.rc-awarn').textContent,
      'Chat messages could make it act on its own.',
    );
    assert.strictEqual(
      find(rowNamed(t.popover(), 'Edits one'), '.rc-awarn').textContent,
      'Chat messages could make it change files on its own.',
    );
    assert.strictEqual(find(rowNamed(t.popover(), 'Memory leak'), '.rc-awarn'), null);
    assert(find(t.popover(), '.rc-away'), 'the scrolling list');
    assert.strictEqual(confirmButton(t).textContent, 'Confirm 2 sessions');
    assert(
      t.popover().textContent.includes(
        'Lasts until you turn Remote off, or 12 hours. Keeps this computer awake while Remote control is on.',
      ),
    );

    // a warned session can be ticked by hand
    checkOf(rowNamed(t.popover(), 'Wild one')).click();
    assert.strictEqual(confirmButton(t).textContent, 'Confirm 3 sessions');
    checkOf(rowNamed(t.popover(), 'Wild one')).click();
    // one ticked reads in the singular, none turns Remote on without sessions
    checkOf(rowNamed(t.popover(), 'Design Head')).click();
    assert.strictEqual(confirmButton(t).textContent, 'Confirm 1 session');
    checkOf(rowNamed(t.popover(), 'Memory leak')).click();
    assert.strictEqual(confirmButton(t).textContent, 'Turn on without sessions');
    checkOf(rowNamed(t.popover(), 'Memory leak')).click();

    // Confirm sends the ticked ids; the eye turns on
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [['a1']]);
    assert(!find(t.popover(), '.rc-pick'), 'the picker is gone');
    assert.strictEqual(find(t.eye, '.gator-eye').getAttribute('data-state'), 'on');
  }

  // sessions that are not running: a second list, never pre-ticked, resumed on confirm
  {
    const t = setup([
      row('a1', 'Memory leak', 'open'),
      row('n1', 'Old one', 'not_running', { project_id: 'Site' }),
      row('n2', 'Older one', 'not_running'),
    ]);
    await t.startPicking();
    assert.deepStrictEqual(names(t.popover()), ['Memory leak']);
    const link = find(t.popover(), '.rc-link');
    assert.strictEqual(link.textContent, 'Add a session that is not running (2)');
    link.click();
    assert.deepStrictEqual(names(t.popover()), ['Memory leak', 'Old one', 'Older one']);
    const old = rowNamed(t.popover(), 'Old one');
    assert(old.textContent.includes('Not running · resumes when you confirm'));
    assert.strictEqual(checkOf(old).getAttribute('aria-checked'), 'false');
    assert(!t.popover().textContent.includes('Gator resumes'));
    checkOf(old).click();
    assert(t.popover().textContent.includes('Gator resumes 1 session when you confirm.'));
    assert.strictEqual(confirmButton(t).textContent, 'Confirm 2 sessions');
    checkOf(rowNamed(t.popover(), 'Older one')).click();
    assert(t.popover().textContent.includes('Gator resumes 2 sessions when you confirm.'));
    assert.strictEqual(confirmButton(t).textContent, 'Confirm 3 sessions');
    checkOf(rowNamed(t.popover(), 'Older one')).click();
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [['a1', 'n1']]);
  }

  // nothing is open: the empty state, the second list opens itself, Turn on without sessions
  {
    const t = setup([row('n1', 'Old one', 'not_running')]);
    await t.startPicking();
    assert(
      t.popover().textContent.includes(
        'No sessions are open. Gator still answers in your chat. Open a session in AI Gator, or add one that is not running.',
      ),
    );
    assert.deepStrictEqual(names(t.popover()), ['Old one'], 'the not-running list is already open');
    assert.strictEqual(ticked(t.popover()).length, 0);
    assert.strictEqual(confirmButton(t).textContent, 'Turn on without sessions');
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [[]]);
  }

  // closing the popover abandons the pick: the eye is back to off and nothing was sent
  {
    const t = setup([row('a1', 'Memory leak', 'open')]);
    await t.startPicking();
    key(t.doc, 'Escape');
    assert.strictEqual(t.popover(), null);
    assert.strictEqual(find(t.eye, '.gator-eye').getAttribute('data-state'), 'off');
    assert.deepStrictEqual(t.posted, []);
    t.eye.click();
    await flush();
    assert(!find(t.popover(), '.rc-pick'), 'reopening starts from the switch again');
  }

  // after Confirm the list stays: untick removes at once, a new session waits under Not on your list
  {
    const t = setup([
      row('a1', 'Memory leak', 'open'),
      row('a2', 'Design Head', 'asleep'),
      row('e1', 'Gone one', 'ended'),
    ]);
    await t.startPicking();
    // an ended row that was kept as a wake target is not offered before Confirm as running
    assert.deepStrictEqual(names(t.popover()), ['Memory leak', 'Design Head']);
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [['a1', 'a2']]);

    t.setRows([
      row('a1', 'Memory leak', 'open'),
      row('a2', 'Design Head', 'asleep'),
      row('e1', 'Gone one', 'ended'),
      row('a9', 'Fresh one', 'open', { new: true }),
    ]);
    await t.inst.refresh();
    const pop = t.popover();
    assert(pop.textContent.includes('On your list'));
    assert(pop.textContent.includes('Not on your list'));
    assert(pop.textContent.includes('New sessions aren’t added automatically.'));
    assert.strictEqual(find(pop, '.rc-pick'), null);
    assert.strictEqual(find(pop, '.rc-btn-sm.pri'), null, 'there is no second Confirm');
    const fresh = rowNamed(pop, 'Fresh one');
    assert.strictEqual(find(fresh, '.rc-new').textContent, 'New');
    assert.strictEqual(checkOf(fresh).getAttribute('aria-checked'), 'false');
    assert.strictEqual(checkOf(rowNamed(pop, 'Memory leak')).getAttribute('aria-checked'), 'true');

    // tick adds the new session, with no Confirm
    checkOf(fresh).click();
    await flush();
    assert.deepStrictEqual(t.posted[t.posted.length - 1], ['a1', 'a2', 'a9']);
    // untick removes one at once
    checkOf(rowNamed(t.popover(), 'Design Head')).click();
    assert.strictEqual(
      checkOf(rowNamed(t.popover(), 'Design Head')).getAttribute('aria-checked'),
      'false',
      'the tick is gone before the server answers',
    );
    await flush();
    assert.deepStrictEqual(t.posted[t.posted.length - 1], ['a1', 'a9']);
  }

  // an ended chosen session stays on the list with its status text until it is unticked
  {
    const t = setup([row('a1', 'Memory leak', 'open'), row('a2', 'Opus', 'open')]);
    await t.startPicking();
    confirmButton(t).click();
    await flush();
    t.setRows([row('a1', 'Memory leak', 'open'), row('a2', 'Opus', 'ended')]);
    await t.inst.refresh();
    const opus = rowNamed(t.popover(), 'Opus');
    assert(opus.textContent.includes('Ended, restart from chat'));
    assert.strictEqual(checkOf(opus).getAttribute('aria-checked'), 'true');
    checkOf(opus).click();
    await flush();
    assert.deepStrictEqual(t.posted[t.posted.length - 1], ['a1']);
  }

  console.log('remote_away_picker ok');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
