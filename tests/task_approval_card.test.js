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
        new RegExp('\\n(?:async )?function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}'),
      );
      assert(match, name + ' not found');
      return match[0];
    })
    .join('\n');

const appSource = pull(read('app.js'), [
  '_approvalLink',
  '_refreshWaitingApprovals',
  '_approvalPageChange',
  '_buildApprovalCard',
]);
const paneSource =
  read('agents-pane.js').match(/\nconst _AP_SEEN_KEY = [^\n]*/)[0] +
  pull(read('agents-pane.js'), [
    '_updateAgentsBadge',
    '_apStatusTasks',
    '_apNeedsApproval',
    '_apApprovalTotal',
    '_apBadgeCounts',
    '_apSeenAt',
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
    this.style = {};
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
    document: { createElement: (t) => new El(t), getElementById: () => null },
    fetch: async (url, opts) => {
      calls.push([url, opts && opts.method]);
      return reply;
    },
    _apRefreshBadge: (countFinished) => calls.push(['badge', countFinished]),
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
    title: 'Copy <b>Budget</b>.xlsx',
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
    'Copy <b>Budget</b>.xlsx',
    'text only',
  );
  const link = t.byClass('approval-target')[1];
  assert.strictEqual(link.href, 'https://contoso.sharepoint.com/q3');
  assert.strictEqual(link.rel, 'noopener noreferrer');
  const [approve, skip] = t.byClass('approval-actions')[0].children;
  assert.strictEqual(approve.textContent, 'Approve copy');
  assert.strictEqual(skip.textContent, "Don't copy");
  assert.strictEqual(
    t.byClass('approval-note')[0].textContent,
    'A task that runs on its own can only copy. The original stays where it is.',
  );

  approve.listeners.click();
  assert.strictEqual(t.card.dataset.state, 'running');
  await tick();
  assert.deepStrictEqual(t.calls[0], ['/api/approvals/a1/approve', 'POST']);
  t = build(
    open,
    ok({ status: 'approved', result: { status: 'copied', dest_url: 'https://x/y' } }),
  );
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(t.card.dataset.state, 'approved');
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, 'Copied');
  assert(
    t.byClass('approval-status')[0].children[0].textContent.includes('original is still there'),
  );
  assert.strictEqual(t.byClass('approval-actions')[0].hidden, true);
  assert.strictEqual(
    t.byClass('approval-status')[0].children.length,
    2,
    'message plus a link to the file',
  );
  assert(
    t.calls.some((c) => c[0] === 'badge'),
    'a decision refreshes the dock badge',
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
  assert.strictEqual(owned.byClass('approval-owner')[1].textContent, "in Priya Shah's OneDrive");
  t = build(open, ok({}));
  assert.strictEqual(
    t.byClass('approval-owner')[1].textContent,
    '(Microsoft 365 did not say whose folder this is)',
  );

  t = build(open, ok({ status: 'skipped' }));
  t.byClass('approval-actions')[0].children[1].listeners.click();
  await tick();
  assert.strictEqual(t.card.dataset.state, 'skipped');
  assert.deepStrictEqual(t.calls[0], ['/api/approvals/a1/skip', 'POST']);

  t = build(open, {
    ok: false,
    status: 409,
    json: async () => ({ detail: 'This approval is no longer open.' }),
  });
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(
    t.card.dataset.state,
    'closed',
    'handled elsewhere is not the same as expired',
  );
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, 'No longer open');

  const kickerAfter = async (reply, button = 0, approval = open) => {
    const card = build(approval, reply);
    card.byClass('approval-actions')[0].children[button].listeners.click();
    await tick();
    return {
      ...card,
      kicker: card.byClass('approval-kicker')[0].textContent,
      said: card.byClass('approval-status')[0].children[0]?.textContent,
    };
  };

  // The heading says what happened, not what was asked for.
  const still = 'The original is still there.';
  for (const [reason, sentence] of [
    ['', still],
    ['locked', 'The file was open or locked, so Gator copied it. ' + still],
    ['not_owner', "The file is in another person's OneDrive, so Gator copied it. " + still],
    ['owner_unchecked', "The file's owner could not be checked, so Gator copied it. " + still],
  ]) {
    t = await kickerAfter(
      ok({ status: 'approved', result: { status: 'copied', reason, message: 'for the model' } }),
    );
    assert.strictEqual(t.kicker, 'Copied');
    assert.strictEqual(t.said, sentence);
  }
  t = await kickerAfter(
    ok({ status: 'approved', result: { status: 'pending', message: 'Accepted.' } }),
  );
  const unfinished =
    'The copy had not finished when Gator last checked. Check the destination folder. ' + still;
  assert.strictEqual(t.kicker, 'Copy started');
  assert.strictEqual(t.said, unfinished);
  assert.strictEqual(t.card.dataset.state, 'copying');
  // Reopened later, a saved answer says the same and keeps why it was copied.
  t = build(
    { ...open, status: 'approved', result: { status: 'pending', reason: 'locked' } },
    ok({}),
  );
  assert.strictEqual(
    t.byClass('approval-status')[0].children[0].textContent,
    'The file was open or locked, so Gator started a copy. ' + unfinished,
  );
  t = build(
    { ...open, status: 'failed', result: { message: 'Not allowed', local_copy: 'C:/a.txt' } },
    ok({}),
  );
  assert.strictEqual(
    t.byClass('approval-status')[0].children[0].textContent,
    'Not allowed. A downloaded copy was left at C:/a.txt',
  );

  // Nobody can say whether it happened: never "failed", and nothing to press.
  const unsure = [
    ok({ status: 'failed', result: { unconfirmed: true, message: 'timed out' } }),
    { ok: false, status: 500, json: async () => ({}) },
    null, // the connection is lost: reading resp.status throws
  ];
  for (const reply of unsure) {
    t = await kickerAfter(reply);
    assert.strictEqual(t.kicker, 'Not confirmed');
    assert.strictEqual(t.said, 'Check the destination folder before you try again.');
    assert.strictEqual(t.byClass('approval-actions')[0].hidden, true);
    assert.strictEqual(t.byClass('approval-note')[0].hidden, true);
  }
  t = build({ ...open, status: 'failed', result: { unconfirmed: true } }, ok({}));
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, 'Not confirmed');

  // An answer that used nothing up leaves the card open.
  t = await kickerAfter({
    ok: false,
    status: 403,
    json: async () => ({ detail: 'Reload Gator.' }),
  });
  assert.strictEqual(t.card.dataset.state, 'open');
  assert.strictEqual(t.said, 'Reload Gator.');
  t = await kickerAfter(null, 1);
  assert.strictEqual(
    t.card.dataset.state,
    'open',
    'a skip that did not get through can be repeated',
  );

  assert.strictEqual(build(open, ok({})).byClass('approval-renamed')[0].hidden, true);
  t = build({ ...open, details: { ...open.details, renamed_to: 'Final.xlsx' } }, ok({}));
  assert.strictEqual(t.byClass('approval-renamed')[0].textContent, 'New name: Final.xlsx');
  assert.strictEqual(t.byClass('approval-renamed')[0].hidden, false);

  // A saved change to something others see says what it writes and where, never "copy".
  const shared = {
    ...open,
    details: {
      kind: 'change',
      action: 'upload',
      title: 'Upload report.xlsx',
      where: "to Reports in the Sales team's files",
      link_name: 'Reports',
      link_url: 'https://contoso.sharepoint.com/reports',
      changes: [{ op: 'add', text: 'New file report.xlsx (1 KB)' }],
      source: 'C:/out/report.xlsx',
    },
  };
  t = build(shared, ok({}));
  let [yes, no] = t.byClass('approval-actions')[0].children;
  assert.deepStrictEqual([yes.textContent, no.textContent], ['Approve upload', 'Skip']);
  assert.strictEqual(
    t.byClass('approval-note')[0].textContent,
    'A task that runs on its own cannot change what others see without you. Nothing has changed yet.',
  );
  assert.strictEqual(
    t.byClass('approval-route')[0].textContent,
    "to Reports in the Sales team's files",
  );
  assert.strictEqual(
    t.byClass('approval-target')[0].href,
    'https://contoso.sharepoint.com/reports',
  );
  t = await kickerAfter(
    ok({ status: 'approved', result: { dest_url: 'https://x/report' } }),
    0,
    shared,
  );
  assert.deepStrictEqual([t.kicker, t.said], ['Uploaded', 'It was uploaded.']);
  assert.strictEqual(t.byClass('approval-status')[0].children[1].href, 'https://x/report');
  const summaryOf = (c) => c.byClass('approval-full')[0].children[0].textContent;
  assert.strictEqual(summaryOf(build(shared, ok({}))), "Show the file's location");
  // An upload still in flight says so.
  t = build(shared, new Promise(() => {}));
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.deepStrictEqual(
    [
      t.byClass('approval-actions')[0].children[0].textContent,
      t.byClass('approval-kicker')[0].textContent,
    ],
    ['Uploading\u2026', 'Uploading'],
  );
  // Not knowing whether it went through, there is somewhere to look.
  const noAnswer = ok({ status: 'failed', result: { unconfirmed: true } });
  const linkAfter = (c) => {
    const a = c.byClass('approval-status')[0].children[1];
    return [a.textContent, a.href];
  };
  assert.deepStrictEqual(linkAfter(await kickerAfter(noAnswer, 0, shared)), [
    'Open the folder',
    'https://contoso.sharepoint.com/reports',
  ]);

  // Nobody else sees a file put in the user's own OneDrive; what needs them is reading it.
  const own = { ...shared, details: { ...shared.details, private: true } };
  assert.strictEqual(
    build(own, ok({})).byClass('approval-note')[0].textContent,
    'A task that runs on its own cannot upload a file from this computer without you. Nothing has been uploaded yet.',
  );

  const edit = { ...shared, details: { ...shared.details, action: 'update' } };
  t = build(edit, ok({}));
  assert.strictEqual(t.byClass('approval-actions')[0].children[0].textContent, 'Approve change');
  assert.strictEqual(summaryOf(t), 'Show exactly what will be saved');
  t = await kickerAfter(ok({ status: 'approved', result: {} }), 0, edit);
  assert.deepStrictEqual([t.kicker, t.said], ['Saved', 'It was saved.']);
  assert.strictEqual(
    t.byClass('approval-status')[0].children[1].href,
    'https://contoso.sharepoint.com/reports',
  );
  t = await kickerAfter(ok({ status: 'failed', result: { unconfirmed: true } }), 0, edit);
  assert.strictEqual(t.said, 'Check it before you try again.');
  assert.deepStrictEqual(linkAfter(t), ['Open it', 'https://contoso.sharepoint.com/reports']);
  // A slide number names the place; it is not something the text goes after.
  const deck = {
    ...edit,
    details: { ...edit.details, changes: [{ op: 'context', text: 'Slide 3' }] },
  };
  assert.strictEqual(
    build(deck, ok({})).byClass('approval-change-context')[0].textContent,
    'Slide 3',
  );

  // Asking again for a card that is already in the chat still takes the user to it.
  const existing = new El('section');
  existing.scrollIntoView = () => (existing.scrolled = true);
  vm.runInNewContext(
    pull(read('app.js'), ['_renderTaskApprovals']) +
      "\n_renderTaskApprovals([{ approval_id: 'a1' }], { focus: true });",
    {
      document: { getElementById: () => new El('div'), querySelector: () => existing },
      window: {},
    },
  );
  assert(existing.scrolled && existing.focused);

  // A file left behind in Downloads is named on the card.
  t = build(
    open,
    ok({
      status: 'failed',
      result: { message: 'Upload failed.', local_copy: 'C:/Downloads/a.txt' },
    }),
  );
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(
    t.byClass('approval-status')[0].children[0].textContent,
    'Upload failed. A downloaded copy was left at C:/Downloads/a.txt',
  );

  // Opening a task's result brings its saved actions with it.
  assert(
    pull(read('app.js'), ['_openTaskResult']).includes('_renderTaskApprovals(t.approvals'),
    'the result view renders the approval cards',
  );

  // A failed or cancelled run says so as well as asking.
  for (const [status, label] of [
    ['done', 'Needs your approval'],
    ['failed', 'Failed \u00B7 needs your approval'],
    ['cancelled', 'Cancelled \u00B7 needs your approval'],
  ]) {
    const rows = new El('div');
    vm.runInNewContext(
      paneSource +
        '\n' +
        pull(read('agents-pane.js'), ['_renderStatus']) +
        '\n_renderStatus(rows);',
      {
        rows: [{ task_id: 't', status, prompt: 'Tidy', pending_approvals: 1 }],
        document: {
          createElement: (tag) => new El(tag),
          getElementById: (id) => (id === 'ap-status-list' ? rows : null),
        },
        _truncate: (s) => s,
        _timeAgo: () => 'now',
        _fmtTokens: () => '0',
      },
    );
    assert.strictEqual(rows.find((c) => c.className === 'ap-attn-label')[0].textContent, label);
    assert(
      rows.find((c) => c.tag === 'button').some((b) => b.textContent === 'Review and approve'),
    );
  }

  // A waiting task is listed however old it is.
  let shown;
  const many = Array.from({ length: 20 }, (_, i) => ({ task_id: 't' + i, status: 'done' }));
  many.push({ task_id: 'old', status: 'failed', pending_approvals: 1 });
  const quiet = () => {};
  const refresh =
    paneSource + '\n' + pull(read('agents-pane.js'), ['_apRefresh']) + '\n_apRefresh();';
  await vm.runInNewContext(refresh, {
    _apNewFormOpen: false,
    _apSelectedJobId: null,
    _rebuildSections: quiet,
    _renderScheduled: quiet,
    _renderBackgroundProcs: quiet,
    _apRenderAttentionChips: quiet,
    _renderStatus: (rows) => (shown = rows),
    document: { getElementById: () => null },
    fetch: async (url) => ({ ok: true, json: async () => (url.includes('tasks') ? many : []) }),
    console,
  });
  assert.strictEqual(shown.length, 15);
  assert.strictEqual(shown[0].task_id, 'old');

  // Many waiting tasks do not push a running one off the list.
  many.length = 0;
  for (let i = 0; i < 16; i++)
    many.push({ task_id: 'w' + i, status: 'done', pending_approvals: 1 });
  many.push({ task_id: 'busy', status: 'running' });
  await vm.runInNewContext(refresh, {
    _apNewFormOpen: false,
    _apSelectedJobId: null,
    _rebuildSections: quiet,
    _renderScheduled: quiet,
    _renderBackgroundProcs: quiet,
    _apRenderAttentionChips: quiet,
    _renderStatus: (rows) => (shown = rows),
    document: { getElementById: () => null },
    fetch: async (url) => ({ ok: true, json: async () => (url.includes('tasks') ? many : []) }),
    console,
  });
  assert(shown.some((row) => row.task_id === 'busy'));

  // Deleting a task with actions waiting asks first; clearing leaves it alone.
  const list = new El('div');
  let asked;
  const sent = [];
  vm.runInNewContext(
    paneSource + '\n' + pull(read('agents-pane.js'), ['_renderStatus']) + '\n_renderStatus(rows);',
    {
      rows: [{ task_id: 't1', status: 'failed', prompt: 'Tidy', pending_approvals: 3 }],
      document: {
        createElement: (tag) => new El(tag),
        getElementById: (id) => (id === 'ap-status-list' ? list : null),
      },
      _truncate: (s) => s,
      _timeAgo: () => 'now',
      _fmtTokens: () => '0',
      _showConfirmModal: (...args) => (asked = args),
      fetch: async (...args) => sent.push(args),
    },
  );
  const buttons = list.find((c) => c.tag === 'button');
  assert(!buttons.some((b) => b.textContent === 'Clear completed'));
  assert(buttons.some((b) => b.textContent === 'Review and approve'));
  buttons.find((b) => b.textContent === 'Delete').listeners.click({ stopPropagation: quiet });
  assert.strictEqual(asked[0], 'Delete this task?');
  assert.strictEqual(
    asked[1],
    '3 actions are waiting for your approval. Deleting the task cancels them.',
  );
  assert.strictEqual(asked[2], 'Delete task');
  assert.strictEqual(asked[4].danger, true);
  assert.strictEqual(sent.length, 0, 'nothing is deleted before the answer');

  t = build({ ...open, expired: true }, ok({}));
  assert.strictEqual(t.card.dataset.state, 'expired');
  assert.strictEqual(
    t.byClass('approval-actions')[0].hidden,
    true,
    'nothing to approve once expired',
  );

  t = build({ ...open, status: 'approved', result: { message: 'Moved.' } }, ok({}));
  assert.strictEqual(t.card.dataset.state, 'approved');

  const badge = new El('span');
  badge.classList.add('hidden');
  const ctx = { document: { getElementById: () => badge }, console };
  vm.runInNewContext(paneSource, ctx);
  // Closing the pane is remembered; the badge states are covered in agents_dock_badge.test.js.
  assert(
    read('agents-pane.js').includes('setTimeout(() => _apRefreshBadge(), 320)'),
    'closing the pane refreshes the badge',
  );
  assert(read('agents-pane.js').includes('Tasks that need you are kept.'));
  // The card says where the file is taken from, and links to it.
  const texts = (card) => card.find(() => true).map((el) => el.textContent);
  const finance = build(
    {
      ...open,
      details: {
        ...open.details,
        title: 'Copy Budget.xlsx',
        file_name: 'Budget.xlsx',
        file_url: 'https://contoso.sharepoint.com/finance/Budget.xlsx',
        source_folder_name: 'Payroll',
        source_folder_url: 'https://contoso.sharepoint.com/finance/Payroll',
        source_owner: 'the Finance site',
      },
    },
    ok({}),
  );
  assert(texts(finance.card).includes('in the Finance site'), 'a Finance source is never left out');
  assert.deepStrictEqual(
    finance.byClass('approval-route-word').map((el) => el.textContent),
    ['from', 'to'],
  );
  const [fileLink, fromLink] = finance.byClass('approval-target');
  assert.strictEqual(fileLink.href, 'https://contoso.sharepoint.com/finance/Budget.xlsx');
  assert.strictEqual(fileLink.textContent, 'Budget.xlsx');
  assert.strictEqual(finance.byClass('approval-title')[0].textContent, 'Copy ');
  assert.strictEqual(fromLink.textContent, 'Payroll');
  assert.strictEqual(
    build(open, ok({})).byClass('approval-target')[0].textContent,
    'its current folder',
  );

  // A decision made with the pane closed does not bring seen tasks back to the dock.
  const dock = new El('span');
  const seen = { status: 'done', completed_at: '2026-12-31T11:00:00+00:00' };
  const decided = {
    document: {
      createElement: (tag) => new El(tag),
      getElementById: (id) => (id === 'dock-agents-badge' ? dock : null),
    },
    fetch: async (url) =>
      url.includes('/approve')
        ? ok({ status: 'approved', result: { message: 'Moved.' } })
        : ok(url.includes('tasks') ? [seen, seen] : []),
    localStorage: { getItem: () => '2026-12-31T12:00:00+00:00' },
    _apNewFormOpen: false,
    _apSelectedJobId: null,
    _rebuildSections: () => {},
    _renderScheduled: () => {},
    _renderBackgroundProcs: () => {},
    _renderStatus: () => {},
    _apRenderAttentionChips: () => {},
    console,
    __approval: open,
  };
  vm.createContext(decided);
  vm.runInContext(
    appSource + paneSource + pull(read('agents-pane.js'), ['_apRefresh', '_apRefreshBadge']),
    decided,
  );
  const last = vm.runInContext('_buildApprovalCard(__approval)', decided);
  last.find((el) => el.className === 'approval-actions')[0].children[0].listeners.click();
  for (let i = 0; i < 10; i++) await tick();
  assert.strictEqual(last.dataset.state, 'approved');
  assert(dock.classList.contains('hidden'), 'seen tasks stay seen');

  // A clear that did not happen says so.
  const completed = new El('div');
  let confirmClear;
  vm.runInNewContext(
    paneSource + '\n' + pull(read('agents-pane.js'), ['_renderStatus']) + '\n_renderStatus(rows);',
    {
      rows: [{ task_id: 't1', status: 'done', prompt: 'Tidy' }],
      document: {
        createElement: (tag) => new El(tag),
        getElementById: (id) => (id === 'ap-status-list' ? completed : null),
      },
      _truncate: (s) => s,
      _timeAgo: () => 'now',
      _fmtTokens: () => '0',
      _showConfirmModal: (...args) => (confirmClear = args[3]),
      fetch: async () => ({ ok: false, status: 503 }),
      console: { warn: () => {} },
    },
  );
  const clear = completed.find((c) => c.textContent === 'Clear completed')[0];
  clear.listeners.click();
  await confirmClear();
  assert.strictEqual(clear.textContent, 'Could not clear. Try again');
  // A saved page change shows what it removes and adds, as text, before anything is approved.
  const pageChange = {
    approval_id: 'p1',
    status: 'pending',
    expired: false,
    details: {
      kind: 'page',
      action: 'update',
      title: 'Update Team status',
      page_title: 'Team status',
      page_url: 'https://wiki.example.test/wiki/spaces/ENG/pages/101',
      space: 'Engineering',
      new_title: '',
      changes: [
        { op: 'context', text: 'Status' },
        { op: 'remove', text: 'Build is green.' },
        { op: 'add', text: '<img src=x onerror=alert(1)>' },
      ],
      more_changes: 3,
      links: ['https://other.example.test/x'],
      source: '<p>&lt;img src=x onerror=alert(1)&gt;</p>',
    },
  };
  const lines = (card, cls) =>
    card.find((c) => c.className.split(' ').includes(cls)).map((c) => c.textContent);
  t = build(pageChange, ok({}));
  assert.strictEqual(t.byClass('approval-title')[0].textContent, 'Update ');
  assert.strictEqual(t.byClass('approval-target')[0].href, pageChange.details.page_url);
  assert.deepStrictEqual(lines(t.card, 'approval-change-remove'), ['\u2212 Build is green.']);
  assert.deepStrictEqual(lines(t.card, 'approval-change-add'), ['+ <img src=x onerror=alert(1)>']);
  assert.deepStrictEqual(lines(t.card, 'approval-change-context'), ['After: Status']);
  assert.deepStrictEqual(lines(t.card, 'approval-link'), ['https://other.example.test/x']);
  assert.strictEqual(t.byClass('approval-source')[0].textContent, pageChange.details.source);
  assert(lines(t.card, 'approval-more')[0].startsWith('3 more lines'));
  assert.strictEqual(t.byClass('approval-route').length, 1, 'no from/to folders for a page');
  const [change, leave] = t.byClass('approval-actions')[0].children;
  assert.strictEqual(change.textContent, 'Approve change');
  assert.strictEqual(leave.textContent, 'Skip');
  assert(t.byClass('approval-note')[0].textContent.includes('Nothing has changed yet'));

  t = build(
    pageChange,
    ok({ status: 'approved', result: { dest_url: pageChange.details.page_url } }),
  );
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert.strictEqual(t.byClass('approval-kicker')[0].textContent, 'Saved');
  assert.strictEqual(
    t.byClass('approval-status')[0].children[0].textContent,
    'The page was updated.',
  );
  assert.strictEqual(t.byClass('approval-status')[0].children[1].textContent, 'Open the page');

  t = build(
    pageChange,
    ok({ status: 'failed', result: { message: 'The page has changed since.' } }),
  );
  t.byClass('approval-actions')[0].children[0].listeners.click();
  await tick();
  assert(t.byClass('approval-note')[0].textContent.includes('check the page'));

  t = build(
    {
      ...pageChange,
      details: { ...pageChange.details, action: 'create', page_url: '', changes: [], links: [] },
    },
    ok({}),
  );
  assert.strictEqual(t.byClass('approval-actions')[0].children[0].textContent, 'Approve page');
  assert(lines(t.card, 'approval-more').some((s) => s.startsWith('Only formatting')));
  console.log('task approval card: ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
