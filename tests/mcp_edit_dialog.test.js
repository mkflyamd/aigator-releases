// The Edit dialog for a saved MCP server: a Form and a JSON tab, Remove living inside it (asked inline, in place of
// the footer), and a read-only JSON tab for a server a plugin manages. Secrets are never shown: they read as {NAME}
// and leaving one alone keeps the stored value.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'mcp_add_modal.js'),
  'utf8',
);

function element(tag) {
  const node = {
    tag,
    children: [],
    textContent: '',
    className: '',
    style: {},
    attrs: {},
    disabled: false,
    value: '',
    dataset: {},
    appendChild(c) {
      this.children.push(c);
      c.parentNode = this;
      return c;
    },
    removeChild(c) {
      this.children = this.children.filter((x) => x !== c);
      c.parentNode = null;
      return c;
    },
    classList: { add() {}, remove() {}, contains: () => false },
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    getAttribute(k) {
      return this.attrs[k];
    },
    addEventListener() {},
    focus() {},
    select() {},
    querySelectorAll() {
      return [];
    },
  };
  Object.defineProperty(node, 'firstChild', { get: () => node.children[0] || null });
  return node;
}

function walk(node, fn) {
  if (!node) return;
  fn(node);
  (node.children || []).forEach((c) => walk(c, fn));
}
function find(node, pred) {
  let hit = null;
  walk(node, (n) => {
    if (!hit && pred(n)) hit = n;
  });
  return hit;
}
const byText = (node, text, tag) =>
  find(node, (n) => n.textContent === text && (!tag || n.tag === tag));
function allText(node) {
  const out = [];
  walk(node, (n) => {
    if (n.textContent) out.push(n.textContent);
  });
  return out.join('\n');
}

function boot({ removeResult = true } = {}) {
  const root = element('div');
  const posts = [];
  const removes = [];
  const context = {
    document: {
      createElement: (tag) => element(tag),
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: (id) => (id === 'mcp-modal-root' ? root : null),
      querySelectorAll: () => [],
      addEventListener() {},
      removeEventListener() {},
      activeElement: null,
      body: element('body'),
    },
    window: {
      _mcpDisplayName: (c) => (c.name === 'snowflake-mcp' ? 'Snowflake MCP' : c.name || c.id),
      removeMcpConnection: async (id, name) => {
        removes.push({ id, name });
        return removeResult;
      },
    },
    navigator: {},
    fetch: async (url, init) => {
      const method = (init && init.method) || 'GET';
      if (method === 'POST' && /\/api\/config\/mcp$/.test(url)) {
        posts.push(JSON.parse(init.body));
        return {
          ok: true,
          json: async () => ({
            id: 'snowflake-mcp',
            name: 'snowflake-mcp',
            transport: 'stdio',
            setup: [],
          }),
        };
      }
      if (/\/api\/config\/mcp$/.test(url))
        return { ok: true, json: async () => ({ connections: [] }) };
      return { ok: true, json: async () => ({ ok: true }) };
    },
    console,
    Set,
    Map,
    setTimeout,
    clearTimeout,
  };
  context.window.document = context.document;
  vm.createContext(context);
  vm.runInContext(source, context);
  return { context, root, posts, removes };
}

const MASK = '••••••••1234';

function conn(extra = {}) {
  return {
    id: 'snowflake-mcp',
    name: 'snowflake-mcp',
    transport: 'stdio',
    command_hint: 'uv',
    args_hint: ['run', 'snowflake-mcp'],
    env_hint: { SNOWFLAKE_ACCOUNT: MASK },
    ...extra,
  };
}

function open(extra, opts) {
  const b = boot(opts);
  b.context.window.openMcpEditModal(conn(extra), {});
  return b;
}

// ── JSON helpers ─────────────────────────────────────────────────────────────────────────────────────────────────

const J = () => boot().context.window._mcpEditJson;
const stdioPayload = () => ({
  transport: 'stdio',
  connection_id: 'snowflake-mcp',
  command: 'uv',
  args: ['run', 'x'],
  env: { SNOWFLAKE_ACCOUNT: MASK },
});

test('the JSON shows the paste shape, with every stored secret as {NAME}', () => {
  const text = J().stringify(stdioPayload());
  const data = JSON.parse(text);
  assert.deepStrictEqual(data, {
    mcpServers: {
      'snowflake-mcp': {
        command: 'uv',
        args: ['run', 'x'],
        env: { SNOWFLAKE_ACCOUNT: '{SNOWFLAKE_ACCOUNT}' },
      },
    },
  });
  assert.ok(!text.includes(MASK));
});

test('a remote server shows its url and its headers as {Name}', () => {
  const text = J().stringify({
    transport: 'http',
    connection_id: 'r',
    url: 'https://x.test/mcp',
    headers: { 'x-api-key': MASK },
  });
  assert.deepStrictEqual(JSON.parse(text).mcpServers.r, {
    url: 'https://x.test/mcp',
    headers: { 'x-api-key': '{x-api-key}' },
  });
});

test('saving {NAME} untouched sends the masked value back so the stored secret is kept', () => {
  const original = stdioPayload();
  const out = J().parse(J().stringify(original), original);
  assert.ok(out.ok, out.error);
  assert.strictEqual(out.patch.env.SNOWFLAKE_ACCOUNT, MASK);
  assert.strictEqual(out.patch.command, 'uv');
});

test('a value typed into the JSON is sent as typed; edits to command and args apply', () => {
  const original = stdioPayload();
  const text = JSON.stringify({
    mcpServers: {
      whatever: {
        command: 'uvx',
        args: ['a', 'b'],
        env: { SNOWFLAKE_ACCOUNT: 'acct-1', NEW: 'v' },
      },
    },
  });
  const out = J().parse(text, original);
  assert.ok(out.ok, out.error);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(out.patch)), {
    command: 'uvx',
    args: ['a', 'b'],
    env: { SNOWFLAKE_ACCOUNT: 'acct-1', NEW: 'v' },
  });
});

test('a placeholder with nothing stored behind it, or the wrong name, is refused in plain words', () => {
  const original = stdioPayload();
  const nothing = J().parse(JSON.stringify({ command: 'uv', env: { OTHER: '{OTHER}' } }), original);
  assert.ok(!nothing.ok && /no saved value/.test(nothing.error), nothing.error);
  const wrong = J().parse(
    JSON.stringify({ command: 'uv', env: { SNOWFLAKE_ACCOUNT: '{SOMETHING_ELSE}' } }),
    original,
  );
  assert.ok(!wrong.ok && /Replace \{SOMETHING_ELSE\}/.test(wrong.error), wrong.error);
});

test('broken JSON, several servers, and a local/remote mix-up each say what is wrong', () => {
  const original = stdioPayload();
  assert.ok(/not valid JSON/.test(J().parse('{', original).error));
  assert.ok(
    /one server at a time/.test(
      J().parse(
        JSON.stringify({ mcpServers: { a: { command: 'x' }, b: { command: 'y' } } }),
        original,
      ).error,
    ),
  );
  assert.ok(
    /use "command", not "url"/.test(
      J().parse(JSON.stringify({ url: 'https://x.test' }), original).error,
    ),
  );
  assert.ok(/Add a "command"/.test(J().parse(JSON.stringify({ args: [] }), original).error));
});

// ── The dialog ───────────────────────────────────────────────────────────────────────────────────────────────────

test('Edit is titled with the readable name, has no Back, and shows Form and JSON tabs', () => {
  const { root } = open();
  assert.strictEqual(byText(root, 'Edit Snowflake MCP').className, 'mcp-modal-title');
  assert.ok(!find(root, (n) => n.className === 'mcp-modal-back'), 'nothing to go back to');
  assert.ok(
    !/Found a/.test(allText(root)),
    'the connect-flow "Found a ..." line is not part of Edit',
  );
  assert.ok(byText(root, 'Form', 'button') && byText(root, 'JSON', 'button'));
});

test('the footer offers Remove server on the left, then Cancel and Save', () => {
  const { root } = open();
  const footer = find(root, (n) => n.className === 'mcp-modal-footer');
  assert.deepStrictEqual(
    footer.children.map((c) => c.textContent || c.className),
    ['Remove server', 'grow', 'Cancel', 'Save'],
  );
});

test('the JSON tab shows the server as {"mcpServers": ...} with secrets as {NAME}', () => {
  const { root } = open();
  byText(root, 'JSON', 'button').onclick();
  const area = find(root, (n) => n.tag === 'textarea');
  const data = JSON.parse(area.value);
  assert.deepStrictEqual(Object.keys(data.mcpServers), ['snowflake-mcp']);
  assert.strictEqual(data.mcpServers['snowflake-mcp'].env.SNOWFLAKE_ACCOUNT, '{SNOWFLAKE_ACCOUNT}');
  assert.ok(!area.value.includes(MASK));
});

test('saving from the JSON tab applies the edit and keeps the stored secret', async () => {
  const { root, posts } = open();
  byText(root, 'JSON', 'button').onclick();
  const area = find(root, (n) => n.tag === 'textarea');
  const data = JSON.parse(area.value);
  data.mcpServers['snowflake-mcp'].command = 'uvx';
  area.value = JSON.stringify(data);
  byText(root, 'Save', 'button').onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(posts.length, 1);
  assert.strictEqual(posts[0].command, 'uvx');
  assert.strictEqual(posts[0].connection_id, 'snowflake-mcp');
  assert.strictEqual(posts[0].env.SNOWFLAKE_ACCOUNT, MASK);
});

test('JSON that does not parse stays on the tab with the reason and saves nothing', async () => {
  const { root, posts } = open();
  byText(root, 'JSON', 'button').onclick();
  const area = find(root, (n) => n.tag === 'textarea');
  area.value = '{ nope';
  byText(root, 'Save', 'button').onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(posts.length, 0);
  const err = find(
    root,
    (n) => n.className === 'mcp-inline-error' && /not valid JSON/.test(n.textContent),
  );
  assert.ok(err && err.style.display !== 'none');
});

test('going back to Form applies the JSON edit to the form', () => {
  const { root } = open();
  byText(root, 'JSON', 'button').onclick();
  const area = find(root, (n) => n.tag === 'textarea');
  const data = JSON.parse(area.value);
  data.mcpServers['snowflake-mcp'].command = 'uvx';
  area.value = JSON.stringify(data);
  byText(root, 'Form', 'button').onclick();
  const cmd = find(root, (n) => n.tag === 'input' && n.value === 'uvx');
  assert.ok(cmd, 'the Command field now reads uvx');
});

test('a plugin-managed server has a read-only JSON tab: Copy only, the reason, and no Save there', () => {
  const { root } = open({ plugin_id: 'snowflake-mcp' });
  byText(root, 'JSON', 'button').onclick();
  const area = find(root, (n) => n.tag === 'textarea');
  assert.ok('readonly' in area.attrs, 'the JSON cannot be typed into');
  assert.ok(byText(root, 'Copy', 'button'));
  assert.ok(
    /Read only: the Snowflake MCP plugin manages this server and overwrites edits when it updates/.test(
      allText(root),
    ),
  );
  assert.strictEqual(byText(root, 'Save', 'button').disabled, true);
  byText(root, 'Form', 'button').onclick();
  assert.strictEqual(
    byText(root, 'Save', 'button').disabled,
    false,
    'the form tab can still be saved',
  );
});

test('a pasted server stays editable in the JSON tab', () => {
  const { root } = open();
  byText(root, 'JSON', 'button').onclick();
  assert.ok(!('readonly' in find(root, (n) => n.tag === 'textarea').attrs));
  assert.strictEqual(byText(root, 'Save', 'button').disabled, false);
});

test('Remove server asks in place of the footer, and Cancel puts the footer back', () => {
  const { root, removes } = open();
  byText(root, 'Remove server', 'button').onclick();
  const footer = find(root, (n) => n.className === 'mcp-modal-footer');
  const text = allText(footer);
  assert.ok(
    /Remove Snowflake MCP\?/.test(text) &&
      /This disconnects it and deletes its saved secrets\./.test(text),
    text,
  );
  assert.strictEqual(removes.length, 0, 'asking is not removing');
  byText(footer, 'Cancel', 'button').onclick();
  assert.ok(byText(root, 'Remove server', 'button') && byText(root, 'Save', 'button'));
});

test('confirming Remove deletes the server and closes the dialog', async () => {
  const { root, removes } = open();
  byText(root, 'Remove server', 'button').onclick();
  const footer = find(root, (n) => n.className === 'mcp-modal-footer');
  byText(footer, 'Remove', 'button').onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepStrictEqual(removes, [{ id: 'snowflake-mcp', name: 'snowflake-mcp' }]);
  assert.ok(!find(root, (n) => n.className === 'mcp-modal'), 'the dialog is gone');
});

test('a Remove that fails keeps the dialog open so the user can try again', async () => {
  const { root } = open({}, { removeResult: false });
  byText(root, 'Remove server', 'button').onclick();
  const footer = find(root, (n) => n.className === 'mcp-modal-footer');
  byText(footer, 'Remove', 'button').onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.ok(
    find(root, (n) => n.className === 'mcp-modal'),
    'the dialog is still open',
  );
  assert.strictEqual(
    byText(
      find(root, (n) => n.className === 'mcp-modal-footer'),
      'Remove',
      'button',
    ).disabled,
    false,
  );
});

test('the Form tab lists each stored secret masked and never filled in', () => {
  const { root } = open();
  const label = byText(root, 'SNOWFLAKE_ACCOUNT', 'label');
  assert.ok(label, 'the secret has a field named after it');
  const input = find(label.parentNode, (n) => n.tag === 'input');
  assert.strictEqual(input.attrs.type, 'password');
  assert.strictEqual(input.value, '');
  assert.strictEqual(input.attrs.placeholder, MASK);
  assert.ok(/Leave a secret blank to keep the saved value\./.test(allText(root)));
});

test('a secret left blank in the Form keeps the stored value; a typed one replaces it', async () => {
  let b = open();
  byText(b.root, 'Save', 'button').onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(b.posts[0].env.SNOWFLAKE_ACCOUNT, MASK);

  b = open();
  const label = byText(b.root, 'SNOWFLAKE_ACCOUNT', 'label');
  find(label.parentNode, (n) => n.tag === 'input').value = 'aigator-fake-api-key';
  byText(b.root, 'Save', 'button').onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(b.posts[0].env.SNOWFLAKE_ACCOUNT, 'aigator-fake-api-key');
});

test('the read-only JSON hint says Save is off', () => {
  const { root } = open({ plugin_id: 'snowflake-mcp' });
  assert.ok(/so Save is off here/.test(allText(root)));
});

test('the Remove confirm button is a danger button, styled red against the dialog footer', () => {
  const { root } = open();
  byText(root, 'Remove server', 'button').onclick();
  const footer = find(root, (n) => n.className === 'mcp-modal-footer');
  assert.strictEqual(byText(footer, 'Remove', 'button').className, 'btn-danger');
  const css = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'style.css'), 'utf8');
  assert.ok(
    /\.mcp-modal-footer \.btn-danger \{\s*color: var\(--danger\);\s*border-color: var\(--danger\);/.test(
      css,
    ),
  );
  assert.ok(
    /\.mcp-modal-footer \.btn-primary:disabled[^{]*\{[^}]*background: var\(--surface2\)/.test(css),
    'a disabled Save is plainly off',
  );
  assert.ok(
    /\.srow\[data-mcp-id\] \.srow-info \{\s*flex: 1 1 calc\(100% - 18px\);/.test(css),
    'on a narrow drawer the dot stays beside the name',
  );
});

test('the read-only hint names the plugin by its display name, without doubling the word plugin', () => {
  const { root } = open({ plugin_id: 'linear-plugin' });
  const text = allText(root);
  assert.ok(/Read only: the linear plugin manages/.test(text), text);
  assert.ok(!/plugin plugin/.test(text));
  const css = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'style.css'), 'utf8');
  assert.ok(/\.mcp-edit-copy \{[^}]*right: 24px;/.test(css), 'Copy sits left of the scrollbar');
});
