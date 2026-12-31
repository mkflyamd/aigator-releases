// A background run's saved action shows as an approval card the user decides on, and the dock badge
// puts "needs approval" ahead of every other signal.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const read = (name) => fs.readFileSync(path.join(__dirname, '..', 'web', 'static', name), 'utf8');
const pull = (source, names) =>
  names
    .map((name) => {
      const match = source.match(
        new RegExp('\\nfunction ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}'),
      );
      assert(match, name + ' not found');
      return match[0];
    })
    .join('\n');

const appSource = pull(read('app.js'), ['_approvalVerbs', '_approvalLink', '_buildApprovalCard']);
const paneSource = pull(read('agents-pane.js'), [
  '_updateAgentsBadge',
  '_apNeedsApproval',
  '_apApprovalTotal',
  '_apBadgeCounts',
]);

class El {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.listeners = {};
    this.attrs = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this._text = '';
    const classes = new Set();
    this.classList = {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
    };
  }
  get textContent() {
    return this._text;
  }
  set textContent(value) {
    this._text = value;
    if (value === '') this.children = [];
  }
  get firstChild() {
    return this.children[0] || null;
  }
  appendChild(c) {
    this.children = this.children.filter((x) => x !== c);
    this.children.push(c);
    return c;
  }
  insertBefore(c, ref) {
    this.children = this.children.filter((x) => x !== c);
    this.children.splice(this.children.indexOf(ref), 0, c);
    return c;
  }
  focus() {
    this.focused = true;
  }
  append(...cs) {
    cs.forEach((c) => this.children.push(c));
  }
  setAttribute(k, v) {
    this.attrs[k] = v;
  }
  addEventListener(name, fn) {
    this.listeners[name] = fn;
  }
  find(pred, out = []) {
    this.children.forEach((c) => {
      if (pred(c)) out.push(c);
      c.find(pred, out);
    });
    return out;
  }
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

function build(approval, reply) {
  const calls = [];
  const context = {
    document: { createElement: (t) => new El(t) },
    fetch: async (url, opts) => {
      calls.push([url, opts && opts.method]);
      return reply;
    },
    _apRefreshBadge: () => calls.push(['badge']),
    _apRefresh: () => calls.push(['refresh']),
    console,
    __approval: approval,
  };
  const card = vm.runInNewContext(appSource + '\n_buildApprovalCard(__approval);', context);
  const byClass = (cls) => card.find((c) => c.className.split(' ').includes(cls));
  return { card, calls, byClass };
}

const open = {
  approval_id: 'a1',
  status: 'pending',
  expired: false,
  details: {
    mode: 'move',
    title: 'Move <b>Budget</b>.xlsx',
    folder_name: 'Q3 Reports',
    folder_url: 'https://contoso.sharepoint.com/q3',
  },
};
const ok = (body) => ({ ok: true, json: async () => body });

(async () => {
  let t = build(open, ok({}));
  assert.strictEqual(t.card.dataset.state, 'open');
  assert.strictEqual(t.card.tag, 'section');
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, 'Needs your approval');
  assert.strictEqual(
    t.byClass('approval-title')[0].textContent,
    'Move <b>Budget</b>.xlsx',
    'text only',
  );
  const link = t.byClass('approval-target')[0];
  assert.strictEqual(link.href, 'https://contoso.sharepoint.com/q3');
  assert.strictEqual(link.rel, 'noopener noreferrer');
  const [approve, skip] = t.byClass('approval-actions')[0].children;
  assert.strictEqual(approve.textContent, 'Approve move');
  assert.strictEqual(skip.textContent, "Don't move");

  approve.listeners.click();
  assert.strictEqual(t.card.dataset.state, 'running');
  await tick();
  assert.deepStrictEqual(t.calls[0], ['/api/approvals/a1/approve', 'POST']);
  t = build(
    open,
    ok({ status: 'approved', result: { message: 'Moved.', dest_url: 'https://x/y' } }),
  );
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(t.card.dataset.state, 'approved');
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, 'Moved');
  assert.strictEqual(t.byClass('approval-actions')[0].hidden, true);
  assert.strictEqual(
    t.byClass('approval-status')[0].children.length,
    2,
    'message plus a link to the file',
  );
  assert(
    t.calls.some((c) => c[0] === 'badge'),
    'the dock badge is refreshed after a decision',
  );

  t = build(
    open,
    ok({ status: 'failed', result: { message: 'The file was not transferred: locked' } }),
  );
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(t.card.dataset.state, 'failed');
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, "Didn't go through");
  assert.strictEqual(
    t.byClass('approval-actions')[0].hidden,
    true,
    'a failed action is not run again: it may already have happened',
  );
  assert(t.byClass('approval-note')[0].textContent.includes('check the destination folder'));

  t = build({ ...open, status: 'failed', result: { message: 'Gator closed.' } }, ok({}));
  assert.strictEqual(t.byClass('approval-actions')[0].hidden, true);

  t = build(open, {
    ok: false,
    status: 503,
    json: async () => ({ detail: 'Gator could not check the file just now.' }),
  });
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(
    t.card.dataset.state,
    'open',
    'nothing was used up, so it can be approved later',
  );
  assert.strictEqual(
    t.byClass('approval-status')[0].children[0].textContent,
    'Gator could not check the file just now.',
  );

  const owned = build(
    { ...open, details: { ...open.details, owner: "Priya Shah's OneDrive" } },
    ok({}),
  );
  assert.strictEqual(owned.byClass('approval-owner')[0].textContent, "in Priya Shah's OneDrive");
  t = build(open, ok({}));
  assert.strictEqual(
    t.byClass('approval-owner')[0].textContent,
    '(Microsoft 365 did not say whose folder this is)',
  );

  t = build(open, ok({ status: 'skipped' }));
  t.byClass('approval-actions')[0].children[1].listeners.click();
  await tick();
  assert.strictEqual(t.card.dataset.state, 'skipped');
  assert.deepStrictEqual(t.calls[0], ['/api/approvals/a1/skip', 'POST']);

  t = build(open, {
    ok: false,
    json: async () => ({ detail: 'This approval is no longer open.' }),
  });
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(t.card.dataset.state, 'expired');

  t = build({ ...open, expired: true }, ok({}));
  assert.strictEqual(t.card.dataset.state, 'expired');
  assert.strictEqual(
    t.byClass('approval-actions')[0].hidden,
    true,
    'nothing to approve once expired',
  );

  t = build({ ...open, status: 'approved', result: { message: 'Moved.' } }, ok({}));
  assert.strictEqual(t.card.dataset.state, 'approved');

  const copy = build({ ...open, details: { ...open.details, mode: 'copy' } }, ok({}));
  assert.strictEqual(copy.byClass('approval-actions')[0].children[0].textContent, 'Approve copy');

  const badge = new El('span');
  badge.classList.add('hidden');
  const ctx = { document: { getElementById: () => badge }, console };
  vm.runInNewContext(paneSource, ctx);
  const set = (count, approvals) =>
    vm.runInContext(`_updateAgentsBadge(${count}, ${approvals})`, ctx);
  set(3, 2);
  assert.strictEqual(badge.textContent, '!');
  assert(badge.classList.contains('is-attention') && !badge.classList.contains('hidden'));
  assert.strictEqual(badge.title, '2 actions need your approval');
  set(3, 0);
  assert.strictEqual(badge.textContent, '3');
  assert(!badge.classList.contains('is-attention'));
  set(0, 0);
  assert(badge.classList.contains('hidden'));

  const tasks = [
    { status: 'done', pending_approvals: 2 },
    { status: 'done', pending_approvals: 0 },
    { status: 'failed', pending_approvals: 3 },
    { status: 'running' },
  ];
  const counts = vm.runInContext(
    'JSON.stringify(_apBadgeCounts(' + JSON.stringify(tasks) + ', 1))',
    ctx,
  );
  assert.deepStrictEqual(JSON.parse(counts), { count: 4, approvals: 2 });
  console.log('task approval card: ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
