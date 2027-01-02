const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { test } = require('node:test');

const src = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'tp-code-agent.js'),
  'utf8',
);
const start = src.indexOf('function _caSetSpacerRightEdge(');
const source = src.slice(start, src.indexOf('\n}', start));

function setRightEdge(left, rightX) {
  const spacer = { style: {}, getBoundingClientRect: () => ({ left }) };
  const document = { getElementById: (id) => (id === 'topbar-drag-spacer' ? spacer : null) };
  new Function('document', 'rightX', source + '\n}\n_caSetSpacerRightEdge(rightX);')(
    document,
    rightX,
  );
  return spacer.style;
}

test('the spacer ends on the seam, measured from its own left edge', () => {
  assert.deepStrictEqual(setRightEdge(80, 500), { flex: '0 0 420px', width: '420px' });
  assert.deepStrictEqual(setRightEdge(80, 40), { flex: '0 0 0px', width: '0px' });
});
