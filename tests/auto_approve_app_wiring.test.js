// How the chat page uses auto-approve: what reaches the model, what the cards and transcript show.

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

test('every approval card can say why it is still asking', () => {
  ['_showBrowserConfirmCard', '_showFailoverConfirmCard', '_showSandboxApproval'].forEach((name) =>
    assert.match(source(name), /auto_note/, name),
  );
});

test('approved steps are tagged, listed under the reply, saved and drawn again', () => {
  assert.match(APP, /msg\.auto_approved/);
  assert.match(APP, /class="aa-tag"[^>]*>Auto-approved</);
  assert.equal(APP.match(/_appendAutoApprovedLine\(bubble, m\.autoApproved\)/g)?.length, 2);
  assert.equal(APP.match(/\.push\(_replyEntry\(\)\)/g)?.length, 2);
});

test('the page has every element the script looks up, and loads it before app.js', () => {
  const ids = [...read('auto_approve.js').matchAll(/\$\('(aa-[a-z-]+)'\)/g)].map((m) => m[1]);
  assert.ok(ids.length > 10);
  new Set(ids).forEach((id) => assert.ok(HTML.includes(`id="${id}"`), id));
  const script = HTML.indexOf('/static/auto_approve.js');
  assert.ok(script > 0 && script < HTML.indexOf('/static/app.js'));
});

test('the app starts the script and keeps it up to date', () => {
  assert.match(APP, /GatorAutoApprove\?\.init\(/);
  assert.match(source('_renderTabBar'), /GatorAutoApprove\?\.isOn\(tab\.id\)/);
  assert.match(source('_renderTabBar'), /GatorAutoApprove\?\.render\(\)/);
  assert.ok((APP.match(/GatorAutoApprove\?\.(refresh|reopen)\(\)/g) || []).length >= 3);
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
  vm.runInNewContext(`${source('_appendAutoApprovedLine')}\n${block[0]}`, {
    window: {
      GatorAutoApprove: {
        savedLine: (labels) => (labels.length ? `Auto-approved: ${labels.join(', ')}` : ''),
      },
    },
    document: { createElement: () => ({ style: {} }) },
    escapeHtml: (text) => text,
    autoLabels: new Set(['Python']),
    full: '',
    prose,
    ...scope,
  });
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
