// Remote control eye hooks the shell toolbar uses: hiding the eye and banner, shared dismissals,
// status pushed from outside, and the popover's reported size.
const assert = require('assert');
const { create } = require('../web/static/remote-header.js');
const { makeDoc } = require('./fake_dom.js');

const HOUR = 3600;
const status = (over) => ({
  state: 'on',
  reason: null,
  channels: [{ name: 'teams', enabled: true, armed: true, link: 'ok' }],
  armed_at: 1000,
  expires_at: 1000 + 12 * HOUR,
  now: 1000 + 60,
  needs_you: [],
  failed: [],
  held: [],
  activity: [],
  ...over,
});
const failing = (id) => status({ failed: [{ id, short: id, project: 'p' }] });

const flush = () => new Promise((resolve) => setImmediate(resolve));

function setup(extra = {}) {
  const doc = makeDoc();
  const log = { banner: [], dismissed: [], bottom: [], fetches: 0 };
  const state = { suppressed: false, live: status() };
  const inst = create({
    document: doc,
    fetch: async () => {
      log.fetches += 1;
      return { ok: true, json: async () => state.live };
    },
    now: () => 0,
    clock: () => '9:41 AM',
    innerWidth: () => 1200,
    onResize() {},
    every() {},
    storage: { getItem: () => '1', setItem() {} },
    openSettings() {},
    setBannerHeight: (px) => log.banner.push(px),
    suppressed: () => state.suppressed,
    onDismissedChange: (ids) => log.dismissed.push(ids),
    setPopoverBottom: (px) => log.bottom.push(px),
    ...extra,
  });
  const eye = inst.button();
  doc.body.append(eye);
  const banner = () => doc.body.querySelector('.rc-banner');
  return { doc, inst, eye, log, state, banner };
}

(async () => {
  // ingest paints the eye without fetching
  {
    const t = setup();
    assert.strictEqual(t.eye.hidden, true);
    t.inst.ingest(status());
    assert.strictEqual(t.eye.hidden, false);
    assert.strictEqual(t.log.fetches, 0);
  }

  // suppressed hides the eye and banner, and the popover closes
  {
    const t = setup();
    t.state.live = failing('a');
    t.inst.ingest(t.state.live);
    assert(t.banner());
    t.eye.click();
    await flush();
    assert(t.inst._state().popover);
    t.state.suppressed = true;
    t.inst.render();
    assert.strictEqual(t.eye.hidden, true);
    assert.strictEqual(t.banner(), null);
    assert.strictEqual(t.inst._state().popover, null);
    assert.strictEqual(t.log.bottom[t.log.bottom.length - 1], 0);
    t.state.suppressed = false;
    t.inst.render();
    assert.strictEqual(t.eye.hidden, false);
    assert(t.banner());
  }

  // the popover reports the bottom edge it needs, and 0 once closed
  {
    const t = setup();
    t.inst.ingest(status());
    t.eye.click();
    await flush();
    assert.strictEqual(t.log.bottom[0], 30 + 8 + 40 + 16);
    t.inst.close();
    assert.strictEqual(t.log.bottom[t.log.bottom.length - 1], 0);
    assert.strictEqual(t.inst._state().popover, null);
  }

  // dismissing a banner is reported; setDismissed from outside hides it without reporting back
  {
    const t = setup();
    t.inst.ingest(failing('a'));
    const x = t.banner().querySelector('.rc-x');
    x.click();
    assert.strictEqual(t.banner(), null);
    assert.deepStrictEqual(t.log.dismissed, [['fail:a']]);

    const u = setup();
    u.inst.ingest(failing('a'));
    u.inst.setDismissed(['fail:a']);
    assert.strictEqual(u.banner(), null);
    assert.deepStrictEqual(u.log.dismissed, []);
  }

  // a dismissal is dropped, and reported, once that banner is gone
  {
    const t = setup();
    t.inst.ingest(failing('a'));
    t.banner().querySelector('.rc-x').click();
    t.log.dismissed.length = 0;
    t.inst.ingest(status());
    assert.deepStrictEqual(t.log.dismissed, [[]]);
    t.inst.ingest(failing('a'));
    assert(t.banner(), 'the same failure shows again after it cleared');
  }

  // dismissals received before any status are kept until a status arrives
  {
    const t = setup();
    t.inst.setDismissed(['fail:a']);
    assert.deepStrictEqual(t.log.dismissed, []);
    t.inst.ingest(failing('a'));
    assert.strictEqual(t.banner(), null);
  }

  // titleTips sets a native tooltip on the eye
  {
    const t = setup({ titleTips: true });
    t.inst.ingest(status());
    assert.strictEqual(t.eye.title, 'Gator on watch');
    assert.strictEqual(t.eye.getAttribute('aria-label'), t.eye.title);
  }

  // without the hooks nothing changes
  {
    const doc = makeDoc();
    const inst = create({
      document: doc,
      fetch: async () => ({ ok: true, json: async () => status() }),
      now: () => 0,
      clock: () => '',
      innerWidth: () => 1200,
      onResize() {},
      every() {},
      setBannerHeight() {},
      storage: { getItem: () => '1', setItem() {} },
      openSettings() {},
    });
    const eye = inst.button();
    doc.body.append(eye);
    inst.ingest(failing('a'));
    assert.strictEqual(eye.hidden, false);
    assert(doc.body.querySelector('.rc-banner'));
    doc.body.querySelector('.rc-x').click();
    assert.strictEqual(doc.body.querySelector('.rc-banner'), null);
  }

  // the module builds no instance of its own when the toolbar asks to manage it
  {
    const fs = require('fs');
    const vm = require('vm');
    const source = fs.readFileSync(require.resolve('../web/static/remote-header.js'), 'utf8');
    const sandbox = { gatorRemoteHeaderManual: true, document: makeDoc() };
    sandbox.window = sandbox;
    vm.runInNewContext(source, sandbox);
    assert(sandbox.remoteHeader && sandbox.remoteHeader.create);
    assert.strictEqual(sandbox.remoteHeader.instance, undefined);
  }

  // two instances with different statuses: a dismissal made in the visible one is not undone by the hidden one
  {
    const a = setup();
    const b = setup();
    b.state.suppressed = true;
    a.inst.ingest(failing('x'));
    b.inst.ingest(status()); // an older status with no banner at all
    a.log.dismissed.length = 0;
    a.banner().querySelector('.rc-x').click();
    assert.deepStrictEqual(a.log.dismissed, [['fail:x']]);
    // relay to the hidden instance, as the shell does
    b.inst.setDismissed(a.log.dismissed[0]);
    assert.deepStrictEqual(b.log.dismissed, [], 'the hidden instance reports nothing back');
    b.inst.ingest(status());
    assert.deepStrictEqual(b.log.dismissed, [], 'and never prunes');
    // the visible instance keeps the dismissal
    a.inst.ingest(failing('x'));
    assert.strictEqual(a.banner(), null);
    assert.deepStrictEqual(a.log.dismissed, [['fail:x']]);
  }

  // a hidden instance does not poll; the first poll after it is shown again does
  {
    const polls = [];
    const t = setup({ every: (fn) => polls.push(fn) });
    t.inst.start();
    await flush();
    const base = t.log.fetches;
    t.state.suppressed = true;
    polls[0]();
    await flush();
    assert.strictEqual(t.log.fetches, base);
    t.state.suppressed = false;
    polls[0]();
    await flush();
    assert.strictEqual(t.log.fetches, base + 1);
  }

  // a hidden toolbar instance holds an old status: it keeps a dismissal it cannot judge and reports nothing
  {
    const t = setup();
    t.inst.ingest(status());
    t.state.suppressed = true;
    t.inst.render();
    t.inst.setDismissed(['fail:y']);
    assert.deepStrictEqual(t.log.dismissed, [], 'a hidden instance does not report');

    // Gator dismissed Y while the toolbar was hidden; the toolbar then becomes active and gets a status with Y
    t.state.suppressed = false;
    t.inst.ingest(failing('y'));
    assert.strictEqual(t.banner(), null, 'Y is still dismissed');
    assert.deepStrictEqual(
      t.log.dismissed,
      [],
      'nothing was reported back, so Gator keeps Y dismissed',
    );

    // once visible, Y is pruned and reported when the failure clears
    t.inst.ingest(status());
    assert.deepStrictEqual(t.log.dismissed, [[]]);
  }

  console.log('remote_header_toolbar ok');
})();
