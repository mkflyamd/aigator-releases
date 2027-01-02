const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { test } = require('node:test');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function fnSource(name) {
  const start = app.indexOf(`  function ${name}(`);
  assert.notStrictEqual(start, -1, `${name} exists in app.js`);
  const end = app.indexOf('\n  }\n', start);
  return app.slice(start, end + '\n  }\n'.length);
}

// The usage row adds height to the panel, so it has to be shown before the
// panel is placed above the model pill; otherwise the panel overlaps the pill.
function openDropdown({ planActive, linkHidden = false, linkOnScreen = false }) {
  const usageRow = { style: { display: 'none' } };
  const planLabel = { hidden: !planActive };
  const stripLink = { hidden: linkHidden, offsetParent: linkOnScreen ? {} : null };
  const elements = {
    'gmd-usage-row': usageRow,
    'model-plan-label': planLabel,
    'model-plan-usage': stripLink,
  };
  const body = { appendChild() {} };
  const modelBtn = { getBoundingClientRect: () => ({ top: 500, right: 300 }) };
  const modelDrop = {
    style: {},
    offsetWidth: 200,
    parentElement: body,
    get offsetHeight() {
      return usageRow.style.display === 'block' ? 100 : 60;
    },
  };
  const document = { body, getElementById: (id) => elements[id] || null };
  const code = [
    fnSource('_positionDrop'),
    fnSource('_syncDropUsageRow'),
    fnSource('_openDrop'),
    'return _openDrop;',
  ].join('\n');
  const openDrop = new Function('modelBtn', 'modelDrop', 'modelSearchInput', 'document', code)(
    modelBtn,
    modelDrop,
    null,
    document,
  );
  openDrop();
  return { top: modelDrop.style.top, usageRow: usageRow.style.display };
}

test('a narrow composer with a plan shows the usage row before placing the panel', () => {
  const opened = openDropdown({ planActive: true });
  assert.strictEqual(opened.usageRow, 'block');
  assert.strictEqual(opened.top, `${500 - 100 - 8}px`);
});

test('the usage row stays hidden when the strip link is visible or not offered', () => {
  assert.strictEqual(openDropdown({ planActive: true, linkOnScreen: true }).usageRow, 'none');
  assert.strictEqual(openDropdown({ planActive: true, linkHidden: true }).usageRow, 'none');
});

test('the usage row closes the panel and presses the strip link', () => {
  const start = app.indexOf("  const gmdUsageOpen = document.getElementById('gmd-usage-open');");
  const end = app.indexOf('\n  }\n', start);
  assert.ok(start !== -1 && end !== -1);
  const done = [];
  let press;
  const elements = {
    'gmd-usage-open': { addEventListener: (type, fn) => (press = fn) },
    'model-plan-usage': { click: () => done.push('usage') },
  };
  const document = { getElementById: (id) => elements[id] };
  new Function('document', '_closeDrop', app.slice(start, end + '\n  }\n'.length))(document, () =>
    done.push('close'),
  );
  press();
  assert.deepStrictEqual(done, ['close', 'usage']);
});

test('without a plan the usage row stays hidden and the panel uses its own height', () => {
  const opened = openDropdown({ planActive: false });
  assert.strictEqual(opened.usageRow, 'none');
  assert.strictEqual(opened.top, `${500 - 60 - 8}px`);
});

test('resizing with the panel open shows or hides the usage row', () => {
  const text = app.replace(/\r\n/g, '\n');
  const from = text.indexOf(
    "  window.addEventListener('resize', () => {\n    if (modelDrop.style.display",
  );
  assert.notStrictEqual(from, -1);
  const source = text.slice(from, text.indexOf('\n  });\n', from) + '\n  });\n'.length);
  const calls = [];
  let resize;
  const modelDrop = { style: { display: 'none' } };
  new Function('window', 'modelDrop', '_syncDropUsageRow', '_positionDrop', source)(
    { addEventListener: (type, fn) => (resize = fn) },
    modelDrop,
    () => calls.push('usage row'),
    () => calls.push('position'),
  );
  resize();
  assert.deepStrictEqual(calls, []);
  modelDrop.style.display = 'flex';
  resize();
  assert.deepStrictEqual(calls, ['usage row', 'position']);
});
