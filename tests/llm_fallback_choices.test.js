// A fallback is only ever another API provider; the real function is cut out of app.js.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8')
  .replace(/\r\n/g, '\n');

test('subscription plans are not offered as a fallback', () => {
  const match = source.match(/^function _llmPopulateFallback\([\s\S]*?\n}\n/m);
  assert(match, '_llmPopulateFallback not found in app.js');
  const options = [];
  const document = {
    getElementById: () => ({ appendChild: (option) => options.push(option.value) }),
    createElement: () => ({}),
  };
  const profiles = [
    { id: 'self', type: 'gateway', name: 'This one' },
    { id: 'a1', type: 'openai', name: 'Other key' },
    { id: 'p1', type: 'subscription', name: 'ChatGPT' },
  ];
  new Function('document', '_llmProfiles', `${match[0]} _llmPopulateFallback('self', '');`)(
    document,
    profiles,
  );
  assert.deepStrictEqual(options, ['a1']);
});
