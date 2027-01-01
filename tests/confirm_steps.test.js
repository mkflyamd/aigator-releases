// A schedule with If / parallel steps shows them as a nested list, and a wide diagram scrolls
// instead of shrinking its text.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const pick = (name) => {
  const m = source.match(
    new RegExp(String.raw`\n(async )?function ${name}\([^)]*\)\s*\{[\s\S]*?\n\}`),
  );
  assert(m, `${name} not found in app.js`);
  return m[0];
};

const element = (tag) => ({
  tag,
  className: '',
  textContent: '',
  children: [],
  append(...nodes) {
    this.children.push(...nodes);
  },
});

const steps = vm.runInNewContext(`${pick('_confirmSteps')}\n_confirmSteps(action, outline);`, {
  document: { createElement: element },
  action: 'Name: n\nSteps:\n1. a\n2. If: q',
  outline: [
    { text: '1. a', children: [] },
    {
      text: '2. If: <img src=x>',
      children: [{ text: 'No: skip', children: [] }],
    },
  ],
});
assert.strictEqual(
  steps.detail,
  'Name: n\nSteps:',
  'the flat copy of the steps is not shown twice',
);
assert.strictEqual(steps.list.tag, 'ul');
assert.strictEqual(steps.list.className, 'confirm-card-steps');
const [first, second] = steps.list.children;
assert.strictEqual(first.textContent, '1. a');
assert.strictEqual(first.children.length, 0);
assert.strictEqual(
  second.textContent,
  '2. If: <img src=x>',
  'model text is set as text, never markup',
);
assert.strictEqual(second.children[0].children[0].textContent, 'No: skip');

const plain = vm.runInNewContext(`${pick('_confirmSteps')}\n_confirmSteps('Name: n', undefined);`, {
  document: { createElement: element },
});
assert.strictEqual(plain.detail, 'Name: n');
assert.strictEqual(plain.list, null);

(async () => {
  const svg = { style: {}, viewBox: { baseVal: { width: 900 } } };
  const box = { style: {}, querySelector: () => svg, remove() {} };
  const ctx = {
    window: { mermaid: { initialize() {}, render: async () => ({ svg: '<svg/>' }) } },
    document: {},
    box,
  };
  await vm.runInNewContext(
    `${pick('_loadMermaid')}\n${pick('_renderConfirmDiagram')}\n_renderConfirmDiagram(box, 'x');`,
    ctx,
  );
  assert.strictEqual(svg.style.minWidth, '720px', 'never scaled below 80%');
  console.log('confirm_steps: ok');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
