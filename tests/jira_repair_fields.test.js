// A rejected Jira create names the fields it needs; the card turns each into an input and the
// next approve sends them back. The real helpers are cut out of app.js and run in a sandbox.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { test } = require('node:test');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8')
  .replace(/\r\n/g, '\n');

function load(name, sandbox = {}) {
  const start = source.indexOf('function ' + name);
  assert(start >= 0, name + ' found');
  const end = source.indexOf('\nfunction ', start + 10);
  vm.createContext(sandbox);
  vm.runInContext(source.slice(start, end) + '\nthis.fn = ' + name + ';', sandbox);
  return sandbox.fn;
}

function fakeElement(tag) {
  const el = {
    tagName: tag,
    children: [],
    dataset: {},
    attrs: {},
    style: {},
    value: '',
    textContent: '',
    classes: new Set(),
    classList: {
      add: (c) => el.classes.add(c),
      remove: (c) => el.classes.delete(c),
      contains: (c) => el.classes.has(c),
    },
    replaceChildren() {
      this.children = [];
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    before(node) {
      this.prev = node;
    },
    remove() {
      this.removed = true;
    },
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    addEventListener(type, fn) {
      (this.listeners ||= {})[type] = fn;
    },
    focus() {
      this.focused = true;
    },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) =>
        n.children.forEach((c) => {
          if (sel === '[data-repair-id]' && c.dataset.repairId) out.push(c);
          walk(c);
        });
      walk(this);
      return sel === '[data-repair-id]' ? out : [];
    },
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    },
  };
  return el;
}

function render(fields, existing = [], chat = {}, extra = {}) {
  const created = [];
  const replaced = [];
  const sandbox = {
    Event: class {
      constructor(type) {
        this.type = type;
      }
    },
    document: {
      createElement: (tag) => {
        const el = fakeElement(tag);
        created.push(el);
        return el;
      },
      getElementById: (id) => chat[id] || null,
    },
    _replaceSelectWithDropdown: (select) => replaced.push(select),
    ...extra,
  };
  const start = source.indexOf('function _makeTellGatorButton');
  const end = source.indexOf(
    '\nfunction ',
    source.indexOf('function _renderJiraRepairFields') + 10,
  );
  vm.createContext(sandbox);
  vm.runInContext(source.slice(start, end) + '\nthis.fn = _renderJiraRepairFields;', sandbox);
  const box = { before: null };
  const card = {
    dataset: { ownerTabId: (extra || {}).cardTab || '' },
    querySelectorAll: () => existing,
    querySelector: () => null,
  };
  const row = fakeElement('div');
  const approveBtn = fakeElement('button');
  approveBtn.parentNode = row;
  sandbox.fn(card, approveBtn, fields);
  created.forEach((el) => {
    if (el.className === 'gcc-repair') box.el = el;
  });
  return { box: row.prev, created, replaced, approveBtn };
}

test('the repair fields are read from the 422 detail', () => {
  const read = load('_repairFieldsFromDetail');
  const detail = JSON.stringify({
    fields: [
      { id: 'customfield_10015', name: 'Start date', type: 'date', allowed: [] },
      { name: 'no id' },
    ],
  });
  assert.strictEqual(JSON.stringify(read(detail).map((f) => f.id)), '["customfield_10015"]');
});

test('anything that is not a field list gives no repair fields', () => {
  const read = load('_repairFieldsFromDetail');
  for (const raw of [
    '',
    'plain text',
    '["a"]',
    '{"Start date":"required"}',
    '{"fields":"x"}',
    'null',
  ]) {
    assert.strictEqual(JSON.stringify(read(raw)), '[]', raw);
  }
});

test('a date field gets a date input, an option field a select, tenant text stays text', () => {
  const { box, created } = render([
    { id: 'd', name: '<b>Start date</b>', type: 'date', allowed: [], message: 'Required' },
    { id: 't', name: 'Team', type: 'option', allowed: [{ id: '11', name: 'Red' }] },
    { id: 'n', name: 'Size', type: 'number', allowed: [] },
  ]);
  const inputs = created.filter((e) => e.dataset.repairId);
  assert.deepStrictEqual(
    inputs.map((e) => [e.dataset.repairId, e.tagName, e.type]),
    [
      ['d', 'input', 'date'],
      ['t', 'select', undefined],
      ['n', 'input', 'number'],
    ],
  );
  assert.strictEqual(box.className, 'gcc-repair');
  assert(created.some((e) => e.textContent === '<b>Start date</b>'));
  assert.deepStrictEqual(
    inputs[1].children.map((o) => [o.value, o.textContent]),
    [
      ['', 'Choose…'],
      ['11', 'Red'],
    ],
  );
});

test('values typed before a rebuild are kept and the old box is removed', () => {
  const old = fakeElement('input');
  old.dataset.repairId = 'd';
  old.value = '2026-12-31';
  const { created } = render([{ id: 'd', name: 'Start date', type: 'date', allowed: [] }], [old]);
  assert.strictEqual(created.find((e) => e.dataset.repairId === 'd').value, '2026-12-31');
});

test('the box opens with one alert sentence, then labelled inputs that reuse the card styles', () => {
  const { box, created } = render([{ id: 'd', name: 'Start date', type: 'date', allowed: [] }]);
  assert.strictEqual(box.children[0].className, 'gcc-repair-msg');
  assert.strictEqual(box.children[0].attrs.role, 'alert');
  assert.strictEqual(
    box.children[0].textContent,
    'Jira needs more information to create this ticket.',
  );
  const label = created.find((e) => e.tagName === 'label');
  const input = created.find((e) => e.dataset.repairId === 'd');
  assert.strictEqual(label.className, 'gcc-field-key');
  assert.strictEqual(label.htmlFor, input.id);
  assert.strictEqual(input.className, 'gcc-field-edit');
  assert.strictEqual(input.attrs['aria-required'], 'true');
  assert.strictEqual(input.focused, true);
  assert(!created.some((e) => e.tagName === 'label' && e.children.length));
});

test('a choice field is swapped for the styled dropdown, never left as a native select', () => {
  const { replaced } = render([
    { id: 't', name: 'Team', type: 'option', allowed: [{ id: '11', name: 'Red' }] },
  ]);
  assert.strictEqual(replaced.length, 1);
  assert.strictEqual(replaced[0].dataset.repairId, 't');
});

test('a hint shows only when it says more than "<name> is required."', () => {
  const hint = load('_repairHint');
  assert.strictEqual(hint({ name: 'Start date', message: 'Start date is required.' }), '');
  assert.strictEqual(hint({ name: 'Start date', message: 'start date is required' }), '');
  assert.strictEqual(hint({ name: 'Start date', message: 'Required by this Jira project.' }), '');
  assert.strictEqual(hint({ name: 'Team', message: 'customfield_10020 is required' }), '');
  assert.strictEqual(
    hint({ name: 'Team', message: 'Pick a team you belong to.' }),
    'Pick a team you belong to.',
  );
  assert.strictEqual(hint({ name: 'A (b)', message: 'A (b) is required.' }), '');
});

test('a field repair is not styled as a failure and success clears the box', () => {
  assert(source.includes("if (!repairFields.length) approveBtn.classList.add('gcc-failed');"));
  assert(source.includes("approveBtn.classList.remove('gcc-failed');"));
  assert(
    source.includes(".querySelectorAll('.gcc-draft-error, .gcc-tell-gator-btn, .gcc-finish-jira')"),
  );
  assert(source.includes('el._destroyDropdown?.()'));
});

test('a field repair offers no Tell Gator button; the inputs are the way forward', () => {
  assert(!source.includes('Do not create a new draft'));
  assert(source.includes("'Tell Gator →'"));
});

test('the approve handler sends the entered values as field_values', () => {
  assert(source.includes('{ field_values: repairValues }'));
  assert(source.includes('_renderJiraRepairFields(card, approveBtn, repairFields)'));
});

function finishRow(url, { clipFails = false } = {}) {
  const anchor = { after: (node) => (anchor.box = node) };
  const removed = [];
  const written = [];
  const timers = [];
  const sandbox = {
    document: { createElement: (tag) => fakeElement(tag) },
    navigator: {
      clipboard: {
        writeText: (t) =>
          clipFails ? Promise.reject(new Error('no')) : (written.push(t), Promise.resolve()),
      },
    },
    setTimeout: (fn, ms) => timers.push([fn, ms]),
  };
  const card = { querySelectorAll: () => [{ remove: () => removed.push(true) }] };
  load('_renderFinishInJira', sandbox)(card, anchor, url, () => 'Title\n\nBody');
  return { anchor, removed, written, timers };
}

const tick = () => new Promise((r) => setImmediate(r));

test('the row is one link that opens the stored https page in a new tab, and nothing else', () => {
  const { anchor, removed } = finishRow('https://jira.example.com/secure/CreateIssue!default.jspa');
  const [link, status] = anchor.box.children;
  assert.strictEqual(anchor.box.className, 'gcc-finish-jira');
  assert.strictEqual(anchor.box.children.length, 2);
  assert.strictEqual(link.tagName, 'a');
  assert.strictEqual(link.className, 'btn-secondary');
  assert.strictEqual(link.href, 'https://jira.example.com/secure/CreateIssue!default.jspa');
  assert.strictEqual(link.target, '_blank');
  assert.strictEqual(link.rel, 'noopener noreferrer');
  assert.strictEqual(link.textContent, 'Copy and finish in Jira ↗');
  assert.strictEqual(status.attrs.role, 'status');
  assert.strictEqual(removed.length, 1);
});

test('without an https url no row is drawn, and an old row is still removed', () => {
  for (const url of [null, undefined, '', 'http://jira.local/x', 'javascript:alert(1)']) {
    const { anchor, removed } = finishRow(url);
    assert.strictEqual(anchor.box, undefined, String(url));
    assert.strictEqual(removed.length, 1);
  }
});

test('clicking the link copies the text, says so, and clears the note later', async () => {
  const { anchor, written, timers } = finishRow('https://jira.example.com/x');
  const [link, status] = anchor.box.children;
  link.listeners.click();
  await tick();
  assert.deepStrictEqual(written, ['Title\n\nBody']);
  assert.strictEqual(status.textContent, 'Copied summary and description.');
  assert.strictEqual(timers[0][1], 3000);
  timers[0][0]();
  assert.strictEqual(status.textContent, '');
});

test('the copy reads the card as it is at click time, not as it was when Jira refused', () => {
  const fields = { summary: { value: 'Edited title' }, description: { value: 'New **body**' } };
  const card = { querySelector: (sel) => fields[/data-jira-edit="(\w+)"/.exec(sel)[1]] || null };
  const copy = load('_jiraDraftCopyText', {});
  assert.strictEqual(
    copy(card, { summary: 'Old', description: 'Old body' }),
    'Edited title\n\nNew **body**',
  );
  const noFields = { querySelector: () => null };
  assert.strictEqual(copy(noFields, { summary: 'S', description: '' }), 'S');
});

test('a clipboard that refuses says so in the status note', async () => {
  const { anchor } = finishRow('https://jira.example.com/x', { clipFails: true });
  const [link, status] = anchor.box.children;
  link.listeners.click();
  await tick();
  assert.strictEqual(status.textContent, "Couldn't copy. Select the text on the card instead.");
});

test('every envelope, even one with no messages, takes the envelope branch with no Tell Gator', () => {
  assert(source.includes('Array.isArray(parsed.fields) && Array.isArray(parsed.messages)'));
  assert(source.includes("'Jira could not create this ticket.'"));
  const branch = source.slice(
    source.indexOf('Array.isArray(parsed.fields) && Array.isArray(parsed.messages)'),
    source.indexOf("typeof parsed === 'object' && !Array.isArray(parsed)"),
  );
  assert(!branch.includes('tellGatorMsg'));
  assert(
    /_renderFinishInJira\(\s*card,\s*repairFields\.length \? approveBtn : errDiv,\s*finishUrl,\s*draftText,\s*blocked,?\s*\)/.test(
      source,
    ),
  );
});

// Hidden with the "Have Gator look it up" button in app.js; restore together.
// test('the box offers Have Gator look it up, asking by field name with the choices Jira accepts', () => {
//   const sent = [];
//   const chatInput = fakeElement('div');
//   chatInput.dispatchEvent = (ev) => sent.push(['input', ev.type, chatInput.textContent]);
//   const chatForm = fakeElement('form');
//   chatForm.dispatchEvent = (ev) => sent.push(['form', ev.type, chatInput.textContent]);
//   const { box } = render(
//     [
//       { id: 'customfield_1', name: 'Fix Version/s', type: 'array', allowed: [{ id: '1', name: '2026.1' }] },
//       { id: 'customfield_2', name: 'Start date', type: 'date', allowed: [] },
//     ],
//     [],
//     { 'chat-input': chatInput, 'chat-form': chatForm },
//   );
//   const lookup = box.children[box.children.length - 1];
//   assert.strictEqual(lookup.className, 'gcc-repair-lookup btn-secondary');
//   assert.strictEqual(lookup.textContent, 'Have Gator look it up →');
//   lookup.listeners.click();
//   const text =
//     'Jira needs a value for Fix Version/s (Jira accepts: 2026.1); Start date. ' +
//     'Please look up the right value, then redraft this ticket with it.';
//   assert.deepStrictEqual(sent, [
//     ['input', 'input', text],
//     ['form', 'submit', text],
//   ]);
// });
//
// test('a long choice list is trimmed in the request', () => {
//   const allowed = Array.from({ length: 15 }, (_, i) => ({ id: String(i), name: 'v' + i }));
//   const chatInput = fakeElement('div');
//   chatInput.dispatchEvent = () => {};
//   const chatForm = fakeElement('form');
//   chatForm.dispatchEvent = () => {};
//   const { box } = render([{ id: 'c', name: 'Version', type: 'array', allowed }], [], {
//     'chat-input': chatInput,
//     'chat-form': chatForm,
//   });
//   box.children[box.children.length - 1].listeners.click();
//   assert(chatInput.textContent.includes('v11, and 3 more)'));
//   assert(!chatInput.textContent.includes('v12'));
// });

test('a person field gets a search box and a hidden id input, and picking a person fills the id', async () => {
  const calls = [];
  const { created } = render(
    [{ id: 'customfield_10105', name: 'Reviewer', type: 'user', allowed: [] }],
    [],
    {},
    {
      _activeTabId: 'other',
      cardTab: 'tab1',
      setTimeout: (fn) => fn(),
      clearTimeout: () => {},
      fetch: async (url) => {
        calls.push(url);
        return {
          json: async () => ({
            users: [{ display_name: 'Wasim Bachani', email: 'w@x.com', mention_id: 'acc-1' }],
          }),
        };
      },
    },
  );
  const hidden = created.find((e) => e.dataset.repairId === 'customfield_10105');
  assert.strictEqual(hidden.type, 'hidden');
  const search = hidden._search;
  const label = created.find((e) => e.tagName === 'label');
  assert.strictEqual(label.htmlFor, search.id);
  assert.strictEqual(search.attrs['aria-required'], 'true');
  assert.strictEqual(search.focused, true);
  search.value = 'wasim';
  await search.listeners.input();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(calls[0], '/api/jira/user-search?q=wasim&context_id=tab1');
  const list = created.find((e) => e.className === 'jira-user-dropdown hidden');
  assert.strictEqual(list.children[0].textContent, 'Wasim Bachani (w@x.com)');
  list.children[0].listeners.mousedown({ preventDefault() {} });
  assert.strictEqual(hidden.value, 'acc-1');
  assert.strictEqual(search.value, 'Wasim Bachani');
  search.value = 'was';
  await search.listeners.input();
  assert.strictEqual(hidden.value, '');
});

test('a person list field with choices keeps the dropdown, not the picker', () => {
  const { created, replaced } = render([
    {
      id: 'u',
      name: 'Owners',
      type: 'array',
      items: 'user',
      allowed: [{ id: 'a', name: 'Ann' }],
    },
  ]);
  assert.strictEqual(replaced.length, 1);
  assert(!created.some((e) => e.type === 'hidden'));
});

test('the Jira Preview renders ADF from the create path and escapes everything else', () => {
  const escapeHtml = load('escapeHtml');
  const adfToHtml = load('_adfToHtml', { escapeHtml });
  const doc = {
    type: 'doc',
    content: [
      { type: 'heading', attrs: { level: 2 }, content: [{ type: 'text', text: 'Plan' }] },
      {
        type: 'paragraph',
        content: [
          { type: 'text', text: '<b>x</b> ', marks: [{ type: 'strong' }] },
          {
            type: 'text',
            text: 'docs',
            marks: [{ type: 'link', attrs: { href: 'https://x.example/a' } }],
          },
          { type: 'mention', attrs: { id: 'abc', text: '@Ana' } },
        ],
      },
      {
        type: 'bulletList',
        content: [{ type: 'listItem', content: [{ type: 'paragraph', content: [] }] }],
      },
      { type: 'codeBlock', content: [{ type: 'text', text: 'a < b' }] },
      {
        type: 'paragraph',
        content: [
          {
            type: 'text',
            text: 'j',
            marks: [{ type: 'link', attrs: { href: 'javascript:alert(1)' } }],
          },
        ],
      },
    ],
  };
  const html = adfToHtml(doc);
  assert.ok(html.startsWith('<h2>Plan</h2><p><strong>&lt;b&gt;x&lt;/b&gt; </strong>'));
  assert.ok(
    html.includes(
      '<a href="https://x.example/a" target="_blank" rel="noopener noreferrer">docs</a>',
    ),
  );
  assert.ok(html.includes('<span class="gcc-mention">@Ana</span>'));
  assert.ok(html.includes('<ul><li><p><br></p></li></ul>'));
  assert.ok(html.includes('<pre><code>a &lt; b</code></pre>'));
  assert.ok(!html.includes('javascript:'));
  assert.ok(!html.includes('<b>'));
});

test('Ctrl+B style formatting wraps the selection, and lines get a prefix', () => {
  const sandbox = {
    escapeHtml: load('escapeHtml'),
    Event: class {
      constructor(type) {
        this.type = type;
      }
    },
  };
  const applyFormat = load('_jiraApplyFormat', sandbox);
  const field = (value, start, end) => {
    const el = {
      value,
      selectionStart: start,
      selectionEnd: end,
      events: [],
      focus() {},
      setRangeText(text, from, to) {
        this.value = this.value.slice(0, from) + text + this.value.slice(to);
      },
      setSelectionRange(a, b) {
        this.selectionStart = a;
        this.selectionEnd = b;
      },
      dispatchEvent(ev) {
        this.events.push(ev.type);
      },
    };
    return el;
  };
  const bold = { name: 'bold', wrap: ['**', '**', 'bold'] };
  const heading = { name: 'heading', line: '# ' };
  const link = { name: 'link', link: true };

  let el = field('say hi', 4, 6);
  applyFormat(el, bold);
  assert.equal(el.value, 'say **hi**');
  assert.deepEqual([el.selectionStart, el.selectionEnd], [6, 8]);
  assert.deepEqual(el.events, ['input']);

  el = field('one\ntwo', 0, 7);
  applyFormat(el, heading);
  assert.equal(el.value, '# one\n# two');

  el = field('', 0, 0);
  applyFormat(el, link);
  assert.equal(el.value, '[link text](https://)');
  assert.deepEqual([el.selectionStart, el.selectionEnd], [12, 20]);
  assert.equal(el.value.slice(el.selectionStart, el.selectionEnd), 'https://');
});
