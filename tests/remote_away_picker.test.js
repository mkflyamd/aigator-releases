// Remote control away list: the picker that turns Remote on, and the same list after Confirm, drawn through
// a small fake DOM.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { create } = require('../web/static/remote-header.js');
const { makeDoc } = require('./fake_dom.js');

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

function setup(
  initialRows,
  { cold = false, on = false, hold = [], remembered = [], nowMs = 0, height, more = false } = {},
) {
  const doc = makeDoc();
  const calls = [];
  const posted = [];
  let rows = initialRows;
  let chosen = null;
  const onStatus = () => status({ state: 'on', expires_at: 1000 + 12 * HOUR });
  let live = on ? onStatus() : status({ state: 'off' });
  let idleFails = false;
  const held = new Set(hold);
  let release = () => {};
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const env = {
    document: doc,
    fetch: async (url, init) => {
      const method = (init && init.method) || 'GET';
      calls.push(method + ' ' + url);
      if ([...held].some((tail) => url.endsWith(tail))) await gate;
      if (url.endsWith('/disarm')) live = status({ state: 'off' });
      const isChosen = (r) => !!chosen && chosen.includes(r.session_id);
      if (url.endsWith('/away/idle')) {
        if (idleFails) return { ok: false, json: async () => ({}) };
        const idle = rows.filter((r) => r.state === 'not_running' && !isChosen(r));
        return { ok: true, json: async () => ({ sessions: idle, more }) };
      }
      if (url.endsWith('/away')) {
        if (method === 'POST') {
          chosen = JSON.parse(init.body).session_ids;
          posted.push(chosen);
          live = status({
            state: 'on',
            expires_at: 1000 + 12 * HOUR,
            channels: [
              { name: 'teams', enabled: true, armed: true, link: 'ok' },
              { name: 'slack', enabled: false, armed: false, link: 'checking' },
            ],
          });
        }
        const listed = rows
          .filter((r) => r.state !== 'not_running' || isChosen(r))
          .map((r) => ({ ...r, state: r.state === 'not_running' ? 'ended' : r.state }));
        const away = {
          confirmed: chosen !== null,
          sessions: listed.map((r) => ({ ...r, chosen: isChosen(r) })),
          idle_count: cold
            ? null
            : rows.filter((r) => r.state === 'not_running' && !isChosen(r)).length,
          idle_remembered: remembered,
          idle_more: more,
        };
        const body = init && init.method === 'POST' ? { ...live, away } : away;
        return { ok: true, json: async () => body };
      }
      return { ok: true, json: async () => live };
    },
    now: () => nowMs,
    clock: () => '9:41 AM',
    innerWidth: () => 1200,
    ...(height ? { innerHeight: () => height } : {}),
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
    release,
    failIdle(v) {
      idleFails = v;
    },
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
const ticked = (node) => rowsIn(node).filter((r) => checkOf(r).checked);
const confirmButton = (t) => find(t.popover(), '.rc-pick .rc-btn-sm.pri');
const rowNamed = (node, name) =>
  rowsIn(node).find((r) => find(r, '.rc-ainfo b').textContent === name);
const listRow = (t) => find(t.popover(), '.rc-listrow');
const openList = (t) => find(t.popover(), '.rc-listrow .rc-link').click();

(async () => {
  // the switch opens the picker: nothing is armed and nothing looks on, asking sessions are ticked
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
    assert.strictEqual(find(t.eye, '.gator-eye').getAttribute('data-state'), 'off');
    assert.strictEqual(find(t.eye, '.rc-tip').textContent, 'Gator off duty');
    assert(t.popover().textContent.includes('Choose sessions'));
    assert(t.popover().textContent.includes('Remote control is off until you turn it on below.'));
    assert.strictEqual(
      find(t.popover(), '.rc-switch').getAttribute('aria-checked'),
      'false',
      'the switch stays off while choosing',
    );
    assert.strictEqual(t.popover().dataset.t, undefined, 'no amber border while choosing');
    assert.strictEqual(find(t.popover(), '.rc-pick .rc-pa .rc-link').textContent, 'Cancel');
    assert.strictEqual(
      find(rowNamed(t.popover(), 'Design Head'), '.rc-aname b').title,
      'Design Head',
      'the full name is in a title',
    );

    assert.deepStrictEqual(names(t.popover()), [
      'Memory leak',
      'Design Head',
      'Wild one',
      'Edits one',
    ]);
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
    assert.strictEqual(confirmButton(t).textContent, 'Turn on with 2 sessions');
    assert(
      t
        .popover()
        .textContent.includes(
          'Lasts until you turn Remote off, or 12 hours. Keeps this computer awake while Remote control is on.',
        ),
    );

    // a warned session can be ticked by hand
    checkOf(rowNamed(t.popover(), 'Wild one')).click();
    assert.strictEqual(confirmButton(t).textContent, 'Turn on with 3 sessions');
    checkOf(rowNamed(t.popover(), 'Wild one')).click();
    // one ticked reads in the singular, none turns Remote on without sessions
    checkOf(rowNamed(t.popover(), 'Design Head')).click();
    assert.strictEqual(confirmButton(t).textContent, 'Turn on with 1 session');
    checkOf(rowNamed(t.popover(), 'Memory leak')).click();
    assert.strictEqual(confirmButton(t).textContent, 'Turn on without sessions');
    checkOf(rowNamed(t.popover(), 'Memory leak')).click();

    // Turn on sends the ticked ids; the eye turns on and the list closes to one row
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [['a1']]);
    assert(!find(t.popover(), '.rc-pick'), 'the picker is gone');
    assert.strictEqual(find(t.eye, '.gator-eye').getAttribute('data-state'), 'on');
    assert.strictEqual(rowsIn(t.popover()).length, 0, 'no checkboxes once it is on');
    assert(listRow(t).textContent.startsWith('1 session on your list'));
    assert.strictEqual(find(listRow(t), '.rc-link').textContent, 'Change');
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
    assert(
      !t.calls.some((c) => c.endsWith('/away/idle')),
      'the list is not fetched until it is opened',
    );
    link.click();
    assert(find(t.popover(), '.rc-skel'), 'the list shows a looking row while it loads');
    await flush();
    assert.deepStrictEqual(names(t.popover()), ['Memory leak', 'Old one', 'Older one']);
    assert.strictEqual(t.calls.filter((c) => c.endsWith('/away/idle')).length, 1);
    const old = rowNamed(t.popover(), 'Old one');
    assert.strictEqual(find(old, '.rc-astat').textContent, 'Not running');
    assert.strictEqual(
      find(old, '.rc-astat').getAttribute('title'),
      'Not running sessions resume when you turn on.',
    );
    assert(t.popover().textContent.includes('Not running sessions resume when you turn on.'));
    assert.strictEqual(checkOf(old).checked, false);
    assert(!t.popover().textContent.includes('Gator resumes'));
    checkOf(old).click();
    assert(t.popover().textContent.includes('Gator resumes 1 session when you turn on.'));
    assert(
      !t.popover().textContent.includes('Not running sessions resume when you turn on.'),
      'only one note shows while a not-running session is ticked',
    );
    checkOf(old).click();
    assert(t.popover().textContent.includes('Not running sessions resume when you turn on.'));
    assert(!t.popover().textContent.includes('Gator resumes'));
    checkOf(old).click();
    assert.strictEqual(confirmButton(t).textContent, 'Turn on with 2 sessions');
    checkOf(rowNamed(t.popover(), 'Older one')).click();
    assert(t.popover().textContent.includes('Gator resumes 2 sessions when you turn on.'));
    assert.strictEqual(confirmButton(t).textContent, 'Turn on with 3 sessions');
    checkOf(rowNamed(t.popover(), 'Older one')).click();
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [['a1', 'n1']]);
  }

  // nothing is open: the empty state, the second list opens itself, Turn on without sessions
  {
    const t = setup([row('n1', 'Old one', 'not_running')]);
    await t.startPicking();
    await flush();
    assert(
      t
        .popover()
        .textContent.includes(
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

  // once on, Change opens the list: untick removes at once, a new session waits under Not on your list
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
    assert(!t.popover().textContent.includes('Changes save as you tick.'));
    openList(t);
    const pop = t.popover();
    assert.strictEqual(find(listRow(t), '.rc-link').textContent, 'Done');
    assert(pop.textContent.includes('Changes save as you tick.'));
    assert(pop.textContent.includes('On your list'));
    assert(pop.textContent.includes('Not on your list'));
    assert(pop.textContent.includes('New sessions aren’t added automatically.'));
    assert.strictEqual(find(pop, '.rc-pick'), null);
    assert.strictEqual(find(pop, '.rc-btn-sm.pri'), null, 'there is no second Confirm');
    const fresh = rowNamed(pop, 'Fresh one');
    assert.strictEqual(find(fresh, '.rc-new').textContent, 'New');
    assert.strictEqual(checkOf(fresh).checked, false);
    assert.strictEqual(checkOf(rowNamed(pop, 'Memory leak')).checked, true);

    // tick adds the new session, with no Confirm
    checkOf(fresh).click();
    await flush();
    assert.deepStrictEqual(t.posted[t.posted.length - 1], ['a1', 'a2', 'a9']);
    // untick removes one at once
    checkOf(rowNamed(t.popover(), 'Design Head')).click();
    assert.strictEqual(
      checkOf(rowNamed(t.popover(), 'Design Head')).checked,
      false,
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
    openList(t);
    const opus = rowNamed(t.popover(), 'Opus');
    assert(opus.textContent.includes('Ended, restart from chat'));
    assert.strictEqual(checkOf(opus).checked, true);
    checkOf(opus).click();
    await flush();
    assert.deepStrictEqual(t.posted[t.posted.length - 1], ['a1']);
  }

  // the picker opens at once with a looking row and the sessions fill in
  {
    const t = setup([row('a1', 'Memory leak', 'open')], { hold: ['/api/remote/away'] });
    await t.open();
    find(t.popover(), '.rc-switch').click();
    await flush();
    assert(find(t.popover(), '.rc-pick'), 'the picker is open before the list answered');
    assert(find(t.popover(), '.rc-skel').textContent.includes('Looking for your sessions'));
    assert.strictEqual(rowsIn(t.popover()).length, 0);
    assert(confirmButton(t).disabled, 'Confirm waits for the list');
    confirmButton(t).click();
    await flush();
    assert.deepStrictEqual(t.posted, [], 'a click on the disabled Confirm sends nothing');
    t.release();
    await flush();
    assert.strictEqual(find(t.popover(), '.rc-skel'), null);
    assert.deepStrictEqual(names(t.popover()), ['Memory leak']);
    assert.strictEqual(confirmButton(t).textContent, 'Turn on with 1 session');
    assert(!confirmButton(t).disabled);
  }

  // the list row counts the sessions, and is closed again every time the popover opens
  {
    const t = setup([row('a1', 'Memory leak', 'open'), row('a2', 'Opus', 'open')]);
    await t.startPicking();
    confirmButton(t).click();
    await flush();
    assert(listRow(t).textContent.startsWith('2 sessions on your list'));
    openList(t);
    assert.strictEqual(rowsIn(t.popover()).length, 2);
    openList(t);
    assert.strictEqual(rowsIn(t.popover()).length, 0, 'Done closes it');
    assert.strictEqual(find(listRow(t), '.rc-link').textContent, 'Change');
    openList(t);
    key(t.doc, 'Escape');
    t.eye.click();
    await flush();
    assert.strictEqual(rowsIn(t.popover()).length, 0, 'closed again on reopening');

    // turned off and on again with the popover still open: closed
    openList(t);
    find(t.popover(), '.rc-switch').click();
    await flush();
    find(t.popover(), '.rc-switch').click();
    await flush();
    confirmButton(t).click();
    await flush();
    assert.strictEqual(rowsIn(t.popover()).length, 0);
  }

  // nothing on the list: the row says so and offers Add
  {
    const t = setup([row('a1', 'Memory leak', 'open')]);
    await t.startPicking();
    checkOf(rowNamed(t.popover(), 'Memory leak')).click();
    confirmButton(t).click();
    await flush();
    assert(listRow(t).textContent.startsWith('No sessions on your list'));
    assert.strictEqual(find(listRow(t), '.rc-link').textContent, 'Add');
    openList(t);
    assert.strictEqual(find(listRow(t), '.rc-link').textContent, 'Done');
    assert.deepStrictEqual(names(t.popover()), ['Memory leak']);
  }

  // Cancel leaves the picker without turning anything on
  {
    const t = setup([row('a1', 'Memory leak', 'open')]);
    await t.startPicking();
    find(t.popover(), '.rc-pick .rc-pa .rc-link').click();
    await flush();
    assert.strictEqual(find(t.popover(), '.rc-pick'), null);
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
    );
  }

  // the switch closes the picker again and arms nothing
  {
    const t = setup([row('a1', 'Memory leak', 'open')]);
    await t.startPicking();
    find(t.popover(), '.rc-switch').click();
    await flush();
    assert.strictEqual(find(t.popover(), '.rc-pick'), null, 'the picker closed');
    assert.strictEqual(find(t.popover(), '.rc-switch').getAttribute('aria-checked'), 'false');
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
      'nothing was armed',
    );
  }

  // the Confirm label keeps AA contrast in light: the darker green, never white on --accent
  // the resume note sits above Confirm whenever a not-running one is ticked, even collapsed or filtered
  {
    const t = setup(
      [
        row('a1', 'Memory leak', 'open'),
        row('n1', 'Old one', 'not_running', { preticked: true }),
        row('n2', 'Other old', 'not_running'),
      ],
      { remembered: ['n1'] },
    );
    await t.startPicking();
    await flush();
    const note = () => {
      const kids = find(t.popover(), '.rc-pick').children;
      const at = kids.findIndex((k) => k.textContent.startsWith('Gator resumes'));
      return at < 0 ? null : { text: kids[at].textContent, before: kids[at + 1] };
    };
    assert.strictEqual(note().text, 'Gator resumes 1 session when you turn on.');
    assert(find(note().before, '.pri'), 'it is directly above Confirm, outside the scrolling body');
    find(t.popover(), '.rc-link').click();
    await flush();
    assert.strictEqual(note().text, 'Gator resumes 1 session when you turn on.', 'collapsed');
    find(t.popover(), '.rc-link').click();
    await flush();
    find(t.popover(), '.rc-search').value = 'other';
    find(t.popover(), '.rc-search').listeners.input[0]();
    assert.strictEqual(note().text, 'Gator resumes 1 session when you turn on.', 'filtered');
    rowsIn(t.popover())[1].querySelector('.rc-check').click();
    assert.strictEqual(note().text, 'Gator resumes 2 sessions when you turn on.');
    rowsIn(t.popover())[1].querySelector('.rc-check').click();
    key(t.doc, 'Escape');
    rowsIn(t.popover())[1].querySelector('.rc-check').click();
    assert.strictEqual(note(), null, 'nothing to resume, no note');
  }

  // the lists keep their height cap only while the popover body does not scroll
  {
    const t = setup([row('a1', 'Memory leak', 'open')]);
    await t.startPicking();
    assert(t.popover().classList.contains('rc-capped'), 'it fits, so the caps stay');
    const body = find(t.popover(), '.rc-pick-body');
    body.scrollHeight = 500;
    body.clientHeight = 300;
    t.inst._place();
    assert(!t.popover().classList.contains('rc-capped'), 'the body scrolls, so the lists are free');
    body.scrollHeight = 300;
    t.inst._place();
    assert(t.popover().classList.contains('rc-capped'));
  }
  {
    const css = fs.readFileSync(path.join(__dirname, '../web/static/remote-header.css'), 'utf8');
    assert(
      /\[data-theme='light'\] \.rc-btn-sm\.pri \{\s*background: var\(--accent2\);/.test(css),
      'light Confirm uses the darker green',
    );
  }

  // turning Remote off does not wait for, or ask for, the list
  {
    const t = setup([row('a1', 'Memory leak', 'open')], { on: true, hold: ['/api/remote/away'] });
    await t.open();
    find(t.popover(), '.rc-switch').click();
    await flush();
    assert(t.calls.includes('POST /api/remote/disarm'));
    assert.strictEqual(find(t.eye, '.gator-eye').getAttribute('data-state'), 'off');
    t.release();
    await flush();
  }

  // the not-running list shows the first rows, then the rest on request; the count shows once known
  {
    const many = Array.from({ length: 12 }, (_, i) => row('n' + i, 'Old ' + i, 'not_running'));
    const t = setup([row('a1', 'Memory leak', 'open'), ...many], { cold: true });
    await t.startPicking();
    const link = find(t.popover(), '.rc-link');
    assert.strictEqual(link.textContent, 'Add a session that is not running');
    link.click();
    await flush();
    assert.strictEqual(names(t.popover()).length, 1 + 8, 'the running one and the first 8');
    const more = find(t.popover(), '.rc-more');
    assert.strictEqual(more.textContent, 'Show 4 more');
    more.click();
    assert.strictEqual(names(t.popover()).length, 1 + 12);
    assert.strictEqual(find(t.popover(), '.rc-more'), null);
    assert.strictEqual(
      find(t.popover(), '.rc-link').textContent,
      'Add a session that is not running (12)',
    );
    assert.strictEqual(t.calls.filter((c) => c.endsWith('/away/idle')).length, 1);
  }

  // a failed lookup says so and can be retried
  {
    const t = setup([row('a1', 'Memory leak', 'open'), row('n1', 'Old one', 'not_running')]);
    await t.startPicking();
    t.failIdle(true);
    find(t.popover(), '.rc-link').click();
    await flush();
    assert(t.popover().textContent.includes('Could not look for sessions.'));
    t.failIdle(false);
    t.popover()
      .querySelectorAll('.rc-link')
      .find((b) => b.textContent === 'Try again')
      .click();
    await flush();
    assert.deepStrictEqual(names(t.popover()), ['Memory leak', 'Old one']);
  }

  // search filters the not-running list by name, keeps ticks, hides "Show more" and clears on Esc
  {
    const many = Array.from({ length: 12 }, (_, i) => row('n' + i, 'Old ' + i, 'not_running'));
    many.push(row('x1', 'Billing report', 'not_running'));
    const t = setup([row('a1', 'Memory leak', 'open'), ...many]);
    await t.startPicking();
    find(t.popover(), '.rc-link').click();
    await flush();
    const search = () => find(t.popover(), '.rc-search');
    const type = (text) => {
      search().value = text;
      search().listeners.input[0]();
    };
    const box = search();
    assert.strictEqual(box.getAttribute('aria-label'), 'Search sessions that are not running');
    assert(find(t.popover(), '.rc-more'), 'the long list is cut before searching');
    const listed = () => names(t.popover()).filter((n) => n !== 'Memory leak');
    type('BILL');
    assert.deepStrictEqual(listed(), ['Billing report']);
    assert.strictEqual(find(t.popover(), '.rc-more'), null, 'no "Show more" while searching');
    rowsIn(t.popover())
      .find((r) => find(r, '.rc-ainfo b').textContent === 'Billing report')
      .querySelector('.rc-check')
      .click();
    type('old 1');
    assert.deepStrictEqual(listed(), ['Old 1', 'Old 10', 'Old 11']);
    type('zzz');
    assert.strictEqual(
      find(t.popover(), '.rc-note[role="status"]').textContent,
      'No sessions match “zzz”.',
    );
    assert.strictEqual(listed().length, 0);
    key(t.doc, 'Escape');
    assert.strictEqual(search().value, '');
    assert.strictEqual(listed().length, 8, 'Esc clears the search first and keeps the picker open');
    type('bill');
    const kept = rowsIn(t.popover())
      .find((r) => find(r, '.rc-ainfo b').textContent === 'Billing report')
      .querySelector('.rc-check');
    assert.strictEqual(kept.checked, true, 'a ticked session stays ticked through filtering');
    find(t.popover(), '.rc-pa .pri').click();
    await flush();
    assert(t.posted[0].includes('x1'));
  }

  // more than 20 not-running sessions: the heading says "20+" and a failed search says so
  {
    const many = Array.from({ length: 20 }, (_, i) => row('n' + i, 'Old ' + i, 'not_running'));
    const link = (t) => find(t.popover(), '.rc-link').textContent;
    const heading = (more) => 'Add a session that is not running (' + (more ? '20+' : '20') + ')';
    for (const more of [true, false]) {
      const t = setup([row('a1', 'Memory leak', 'open'), ...many], { more });
      await t.startPicking();
      assert.strictEqual(link(t), heading(more));
      find(t.popover(), '.rc-link').click();
      await flush();
      assert.strictEqual(link(t), heading(more));
      const search = find(t.popover(), '.rc-search');
      search.value = 'zzz';
      search.listeners.input[0]();
      assert.strictEqual(
        find(t.popover(), '.rc-note[role="status"]').textContent,
        more ? 'No match in your 20 newest sessions.' : 'No sessions match “zzz”.',
      );
    }
  }

  // a not-running row says how long ago it was last used, only when the server gave a time
  {
    const noon = new Date(2026, 11, 25, 12, 0).getTime();
    const at = (d, h) => new Date(2026, 11, d, h, 0).getTime() / 1000;
    const t = setup(
      [
        row('a1', 'Memory leak', 'open'),
        row('n1', 'Minutes', 'not_running', { last_active_at: noon / 1000 - 30 * 60 }),
        row('n2', 'Hours', 'not_running', { last_active_at: noon / 1000 - 2 * HOUR }),
        row('n3', 'Yesterday', 'not_running', { last_active_at: at(24, 9) }),
        row('n4', 'Old', 'not_running', { last_active_at: at(20, 9) }),
        row('n5', 'Undated', 'not_running'),
      ],
      { nowMs: noon },
    );
    await t.startPicking();
    find(t.popover(), '.rc-link').click();
    await flush();
    const line = (name) =>
      find(
        rowsIn(t.popover()).find((r) => find(r, '.rc-ainfo b').textContent === name),
        '.rc-aproj',
      ).textContent;
    const date = new Date(2026, 11, 20, 9).toLocaleDateString([], {
      month: 'short',
      day: 'numeric',
    });
    assert.strictEqual(line('Minutes'), 'Gator · 30m ago');
    assert.strictEqual(line('Hours'), 'Gator · 2h ago');
    assert.strictEqual(line('Yesterday'), 'Gator · yesterday');
    assert.strictEqual(line('Old'), 'Gator · ' + date);
    assert.strictEqual(line('Undated'), 'Gator');
  }

  // the last choice is ticked again, and a remembered not-running session opens the list ticked
  {
    const t = setup(
      [
        row('a1', 'Memory leak', 'open', { preticked: false }),
        row('a2', 'Asks first', 'open', { preticked: true }),
        row('n1', 'Old one', 'not_running', { preticked: true }),
        row('n2', 'Other old', 'not_running'),
      ],
      { remembered: ['n1'] },
    );
    await t.startPicking();
    await flush();
    const checks = () =>
      rowsIn(t.popover()).map((r) => [
        find(r, '.rc-ainfo b').textContent,
        find(r, '.rc-check').checked,
      ]);
    assert.deepStrictEqual(checks(), [
      ['Memory leak', false],
      ['Asks first', true],
      ['Old one', true],
      ['Other old', false],
    ]);
    find(t.popover(), '.rc-pa .pri').click();
    await flush();
    assert.deepStrictEqual(t.posted[0].sort(), ['a2', 'n1']);
  }

  // the popover fits a short window: it is capped to the space under the eye and the list scrolls
  {
    const t = setup([row('a1', 'Memory leak', 'open')], { height: 600 });
    await t.startPicking();
    const pop = t.popover();
    const max = parseInt(pop.style.maxHeight, 10);
    assert(max >= 160 && max <= 600, 'max-height ' + pop.style.maxHeight);
    const body = find(pop, '.rc-pick-body');
    assert(body, 'the lists scroll in their own area');
    assert.strictEqual(find(pop, '.rc-pick-body .rc-pa'), null, 'Confirm stays outside it');
    assert(find(pop, '.rc-pick .rc-pa .pri'));
    assert(pop.textContent.includes('Lasts until you turn Remote off'));
    assert(!body.textContent.includes('Lasts until you turn Remote off'), 'footer stays outside');
  }
  {
    const css = fs.readFileSync(
      path.join(__dirname, '..', 'web', 'static', 'remote-header.css'),
      'utf8',
    );
    assert(/\.rc-pop \{[^}]*max-height: calc\(100vh - 24px\)/.test(css));
    assert(/\.rc-pick-body \{[^}]*overflow-y: auto/.test(css));
    assert(/\.rc-pick-body::-webkit-scrollbar-thumb/.test(css));
    assert(/\.rc-capped \.rc-away \{[^}]*max-height/.test(css));
    assert(!/^\.rc-away \{[^}]*max-height/m.test(css), 'no cap unless capped');
    assert(/\.rc-listrow \{[^}]*justify-content: space-between;/.test(css));
    assert(/\.rc-search \{[^}]*var\(--surface\);[^}]*1px solid var\(--border\);/.test(css));
    assert(/\.rc-search:focus-visible \{[^}]*outline: 2px solid/.test(css));
    assert(/\[data-theme='light'\] \.rc-pop \{\s*--rc-thumb: color-mix/.test(css));
  }

  console.log('remote_away_picker ok');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
