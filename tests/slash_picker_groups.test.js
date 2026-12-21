const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function extract(name) {
  const m = source.match(new RegExp(`function ${name}\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}`));
  assert(m, `${name} not found in app.js`);
  return m[0];
}
// Prettier may wrap the set across lines, so read the whole declaration rather than one line of it. It must end at
// the `]);` that closes `new Set([`, not at the first `];` in a later function.
const acronyms = source.match(/const _PICKER_ACRONYMS = new Set\(\[[\s\S]*?\]\);/);
assert(acronyms, '_PICKER_ACRONYMS not found in app.js');

function el(tag) {
  return {
    tag,
    children: [],
    attrs: {},
    className: '',
    textContent: '',
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    appendChild(c) {
      this.children.push(c);
      return c;
    },
  };
}

const ctx = vm.runInNewContext(
  `${acronyms[0]}\n${extract('_readableSkillName')}\n${extract('_pickerRowText')}\n` +
    `${extract('_pickerGroupOf')}\n${extract('_groupPickerSkills')}\n${extract('_addPickerGroup')}\n` +
    '({ _readableSkillName, _pickerRowText, _groupPickerSkills, _addPickerGroup });',
  { document: { createElement: el } },
);

const skill = (id, over) =>
  Object.assign({ id, label: id, chipAlias: id, _userCreated: true, category: 'Community' }, over);
const mcp = (id, label) => ({ id, label, chipAlias: id, _mcpInjected: true });
const app = (id, label) => ({ id, label, chipAlias: id });

// Readable names
assert.strictEqual(ctx._readableSkillName('snowflake-mcp-2.1.2.zip'), 'Snowflake MCP');
assert.strictEqual(ctx._readableSkillName('motlab-assets'), 'Motlab Assets');
assert.strictEqual(ctx._readableSkillName('slack_gif_creator'), 'Slack Gif Creator');

// Row text: the right-hand text is always a readable name
let t = ctx._pickerRowText(skill('snowflake-mcp', { label: 'snowflake-mcp-2.1.2.zip' }));
assert.deepStrictEqual({ ...t }, { alias: 'snowflake-mcp', right: 'Snowflake MCP' });
t = ctx._pickerRowText(skill('motlab-assets__motlab', { label: 'Motlab' }));
assert.deepStrictEqual({ ...t }, { alias: 'motlab', right: 'Motlab Assets' });
t = ctx._pickerRowText(
  skill('git-issue-creator', { label: 'Git Issue Creator', category: 'Mine' }),
);
assert.deepStrictEqual({ ...t }, { alias: 'git-issue-creator', right: 'Git Issue Creator' });
t = ctx._pickerRowText(skill('pdf'));
assert.strictEqual(t.right, 'PDF', 'a label that is just the id is made readable');

// An MCP row reads like the Settings page and differs from a skill of the same name
t = ctx._pickerRowText(mcp('snowflake-mcp', 'snowflake-mcp'));
assert.deepStrictEqual({ ...t }, { alias: 'snowflake-mcp', right: 'Snowflake MCP server' });
assert.notStrictEqual(
  t.right,
  ctx._pickerRowText(skill('snowflake-mcp', { label: 'snowflake-mcp-2.1.2.zip' })).right,
);
assert.strictEqual(ctx._pickerRowText(mcp('mcp-linear', 'Linear')).right, 'Linear server');
assert.strictEqual(
  ctx._pickerRowText(mcp('x', 'Adobe Express add-on')).right,
  'Adobe Express add-on server',
);
assert.strictEqual(ctx._pickerRowText(mcp('x', 'Some server')).right, 'Some server');

// Grouping: order, membership, empty groups dropped
const all = [
  app('teams', 'Teams'),
  skill('zeta'),
  mcp('mcp-linear', 'Linear'),
  skill('alpha'),
  skill('mine-b', { label: 'Mine B', category: 'Mine' }),
  skill('mine-a', { label: 'Mine A', category: 'Mine' }),
  app('g-gmail', 'Gmail'),
];
let groups = ctx._groupPickerSkills(all, false);
assert.deepStrictEqual(Array.from(groups.map((g) => g.title)), ['Skills', 'MCP servers', 'Apps']);
assert.deepStrictEqual(
  Array.from(groups[0].items.map((s) => s.id)),
  ['mine-a', 'mine-b', 'alpha', 'zeta'],
  'own skills first, then A-Z',
);
assert.deepStrictEqual(Array.from(groups[1].items.map((s) => s.id)), ['mcp-linear']);
assert.deepStrictEqual(
  Array.from(groups[2].items.map((s) => s.id)),
  ['teams', 'g-gmail'],
  'Google services sit under Apps',
);

groups = ctx._groupPickerSkills([mcp('mcp-linear', 'Linear')], true);
assert.deepStrictEqual(
  Array.from(groups.map((g) => g.title)),
  ['MCP servers'],
  'a group with no matches disappears',
);

groups = ctx._groupPickerSkills([skill('zeta'), skill('alpha')], true);
assert.deepStrictEqual(
  Array.from(groups[0].items.map((s) => s.id)),
  ['zeta', 'alpha'],
  'a query keeps relevance order',
);

// Group element: labelled, announced once
const dd = el('div');
const g = ctx._addPickerGroup(dd, 'MCP servers');
assert.strictEqual(g.attrs.role, 'group');
assert.strictEqual(g.attrs['aria-label'], 'MCP servers');
assert.strictEqual(g.children[0].attrs['aria-hidden'], 'true');
assert.strictEqual(g.children[0].textContent, 'MCP servers');
assert.strictEqual(dd.children[0], g);

console.log('slash_picker_groups: PASS');
