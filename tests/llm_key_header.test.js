// The provider form must not fill in a key header the user did not type.
// The real form functions are cut out of app.js and run against stub elements.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8')
  .replace(/\r\n/g, '\n');

function cut(pattern) {
  const match = source.match(pattern);
  assert(match, `${pattern} not found in app.js`);
  return match[0];
}

const fn = (name) => cut(new RegExp(`^function ${name}\\([\\s\\S]*?\\n}\\n`, 'm'));
const formHtml = cut(/^const _LLM_FORM_HTML =[\s\S]*?';\n/m);

function form() {
  const elements = {};
  const element = () => ({
    value: '',
    style: {},
    listeners: {},
    addEventListener(type, handler) {
      this.listeners[type] = handler;
    },
    focus() {},
    appendChild() {},
    insertBefore() {},
    querySelector: () => null,
  });
  const document = {
    getElementById: (id) => (id === 'llm-edit-form' ? null : (elements[id] ||= element())),
    createElement: () => ({ firstElementChild: element() }),
  };
  const show = new Function(
    'document',
    `const _LLM_BASE_URLS = {}; let _llmFormMode, _llmEditingId;
     const _LLM_FORM_HTML = '';
     const _llmPopulateFallback = () => {}, _llmCddPopulate = () => {};
     const _saveLlmProfile = () => {}, _hideLlmForm = () => {};
     ${fn('_llmUpdateVisibility')}
     ${fn('_llmFillForm')}
     ${fn('_showLlmForm')}
     return _showLlmForm;`,
  )(document);
  return {
    show,
    header: () => document.getElementById('llm-key-header').value,
    pick(type) {
      const select = document.getElementById('llm-type');
      select.value = type;
      select.listeners.change();
    },
  };
}

test('a new provider starts with an empty key header', () => {
  const f = form();
  f.show('create');
  assert.strictEqual(f.header(), '');
});

test('switching provider type never fills in a key header', () => {
  const f = form();
  f.show('create');
  f.pick('openai-compatible');
  assert.strictEqual(f.header(), '');
  f.pick('gateway');
  assert.strictEqual(f.header(), '');
});

test('editing a gateway saved without a key header keeps it empty', () => {
  const f = form();
  f.show('edit', { id: 'p1', type: 'gateway', api_key_header: '' });
  assert.strictEqual(f.header(), '');
});

test('editing a gateway shows the header it was saved with', () => {
  const f = form();
  f.show('edit', { id: 'p1', type: 'gateway', api_key_header: 'api-key' }); // pragma: allowlist secret
  assert.strictEqual(f.header(), 'api-key');
});

test('the key header box gives an example and says when to leave it blank', () => {
  assert.match(formHtml, /id="llm-key-header"[^>]*placeholder="e\.g\. Ocp-Apim-Subscription-Key"/);
  assert(formHtml.includes('Leave blank if your gateway takes a standard API key.'));
});
