/**
 * Chat renders generated images inline instead of as bare links.
 *
 * applyInline must turn ![alt](url) into an <img> only for /api/files/ paths and
 * allowlisted https hosts; every other URL stays a plain link so model output
 * cannot beacon data out through an image request. A failed image is swapped for
 * an "unavailable" card by a delegated capture-phase listener (CSP forbids inline
 * onerror handlers).
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'static', 'app.js'), 'utf8');

function slice(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.notStrictEqual(start, -1, `${startMarker} must exist in app.js`);
  const end = source.indexOf(endMarker, start);
  assert.notStrictEqual(end, -1, `${endMarker} must follow ${startMarker}`);
  return source.slice(start, end);
}

const code =
  slice('function escapeHtml(', '\n}\n') +
  '\n}\n' +
  slice('function gatorActionAttrs(', '\n}\n') +
  '\n}\n' +
  slice('const INLINE_IMAGE_HOSTS', '\n// ── end inline images') +
  '\nthis.applyInline = applyInline;';
const ctx = { window: { __INLINE_IMAGE_HOSTS__: ['images.example'] }, URL };
vm.createContext(ctx);
vm.runInContext(code, ctx);
const render = (md) => ctx.applyInline(ctx.escapeHtml ? ctx.escapeHtml(md) : md);

const TXT2IMG = 'https://images.example/mcp/txt2img/images/a42668ca.png?token=abc.def&x=1';

(function allowedHostRendersImage() {
  const out = render(`![flower](${TXT2IMG})`);
  assert.ok(out.includes('<img '), `expected <img>, got: ${out}`);
  assert.ok(out.includes('class="chat-inline-img"'), out);
  assert.ok(out.includes('alt="flower"'), out);
  assert.ok(out.includes('referrerpolicy="no-referrer"'), out);
  assert.ok(
    out.includes(
      'src="/api/inline-image?url=https%3A%2F%2Fimages.example%2Fmcp%2Ftxt2img%2Fimages%2Fa42668ca.png%3Ftoken%3Dabc.def%26x%3D1"',
    ),
    `remote images must load through the caching proxy: ${out}`,
  );
  assert.ok(
    out.includes(
      'data-orig-src="https://images.example/mcp/txt2img/images/a42668ca.png?token=abc.def&amp;x=1"',
    ),
    `original URL must be kept for download/save: ${out}`,
  );
  assert.ok(!out.includes('<a '), `image must not also be linkified: ${out}`);
})();

(function imageHasDownloadAndSaveActions() {
  const out = render('![chart](/api/files/r/chart.png)');
  assert.ok(out.includes('class="chat-inline-img-wrap is-loading"'), out);
  assert.ok(out.includes('class="chat-inline-img-actions"'), out);
  assert.ok(/data-call="gatorImageDownload"/.test(out), `no Download action: ${out}`);
  assert.ok(/data-call="gatorImageSave"/.test(out), `no Save action: ${out}`);
  assert.ok(!/\sonclick=/i.test(out), 'inline handlers are blocked by CSP');
  assert.ok(!out.includes('<a '), 'actions are buttons, not links');
})();

(function actionsAreWiredAndAllowlisted() {
  const allow = slice('const GATOR_ACTIONS', ']);');
  assert.ok(allow.includes("'gatorImageDownload'"), 'gatorImageDownload not in GATOR_ACTIONS');
  assert.ok(allow.includes("'gatorImageSave'"), 'gatorImageSave not in GATOR_ACTIONS');
  const handlers = slice('async function _fetchChatImage(', '\n// ── end inline images');
  assert.ok(handlers.includes("'/api/inline-image?url='"), 'download must use the proxy route');
  assert.ok(handlers.includes("'/api/inline-image/save'"), 'Save as must use the save route');
  assert.ok(!handlers.includes('showSaveFilePicker'), 'Electron lacks a reliable save picker');
})();

(function apiFilesPathRendersImage() {
  const out = render('![chart](/api/files/4163339f0736/chart.png)');
  assert.ok(out.includes('<img '), out);
  assert.ok(out.includes('src="/api/files/4163339f0736/chart.png"'), out);
  assert.ok(!out.includes('file-temp-tag'), `no link marker on an image: ${out}`);
})();

(function otherHostsStayLinks() {
  for (const url of [
    'https://evil.example/pixel.png?d=secret',
    'https://images.example.evil.example/x.png',
    'https://images.example@evil.example/x.png',
    'http://images.example/x.png',
    '/api/other/endpoint',
    '/api/files/../secret',
  ]) {
    const out = render(`![x](${url})`);
    assert.ok(!out.includes('<img'), `must not render <img> for ${url}: ${out}`);
    assert.ok(!out.includes('!<a'), `stray "!" before link for ${url}: ${out}`);
    assert.ok(out.includes('<a '), `must fall back to a link for ${url}: ${out}`);
  }
})();

(function hostsComeFromTheServerList() {
  const other = '![x](https://later.example/a.png)';
  assert.ok(!render(other).includes('<img'), 'an unconnected host must stay a link');
  ctx.window.setInlineImageHosts(['later.example', 'Images.Example', 42, '', null]);
  assert.ok(render(other).includes('<img '), 'a host the server listed renders inline');
  assert.ok(render(`![x](${TXT2IMG})`).includes('<img '), 'host names are compared lowercase');
  ctx.window.setInlineImageHosts('not a list');
  assert.ok(!render(other).includes('<img'), 'a malformed list trusts nothing');
  ctx.window.setInlineImageHosts(['images.example']);
  assert.strictEqual(
    ctx.window.registerInlineImageHost,
    undefined,
    'no client-side host rule remains',
  );
})();

(function sameAuthorityCasesAsTheServer() {
  const fixture = JSON.parse(
    fs.readFileSync(path.join(__dirname, 'fixtures', 'inline_image_authority.json'), 'utf8'),
  );
  ctx.window.setInlineImageHosts(fixture.hosts);
  for (const { url, allowed } of fixture.urls) {
    const out = render(`![x](${url})`);
    assert.strictEqual(
      out.includes('<img '),
      allowed,
      `${url} should ${allowed ? '' : 'not '}render inline: ${out}`,
    );
  }
  ctx.window.setInlineImageHosts(['images.example']);
})();

(function reloadingConnectionsDropsDisabledHosts() {
  const gone = '![x](https://images.example/a.png)';
  const kept = '![x](https://kept.example/a.png)';
  assert.ok(render(gone).includes('<img '), 'precondition: the bootstrap host renders inline');
  ctx.window.setInlineImageHosts(['kept.example']);
  assert.ok(!render(gone).includes('<img'), 'a host no longer connected must go back to a link');
  assert.ok(render(gone).includes('<a '), 'a dropped host falls back to a link');
  assert.ok(render(kept).includes('<img '), 'a host that is still connected keeps rendering');
  ctx.window.setInlineImageHosts([]);
  assert.ok(!render(kept).includes('<img'), 'no connections means no remote images');
  ctx.window.setInlineImageHosts(['images.example']);
})();

// ── The connections loader: overlapping loads and failed refreshes ─────────────

async function runLoader(responses) {
  const loaderCode = source.slice(
    source.indexOf('let _mcpLoadGeneration'),
    source.indexOf('// Reload connections each time the Settings drawer opens'),
  );
  assert.ok(
    loaderCode.includes('_loadMcpConnections'),
    'loader must follow the generation counter',
  );
  const hostsSeen = [];
  const calls = [];
  const lctx = {
    window: {
      setInlineImageHosts: (hosts) => hostsSeen.push(hosts),
      registerMcpSkill: () => {},
    },
    fetch: (url) => {
      calls.push(url);
      return responses[calls.length - 1]();
    },
    mcpList: { firstChild: null, removeChild() {}, appendChild() {} },
    document: { createElement: () => ({ style: {} }) },
    _renderMcpConnections: () => {},
    // The loader slice also holds the connecting-row poll scheduler, so the fake context needs timer stubs or the
    // final _scheduleMcpPoll throws and the catch path clears the hosts the test is about.
    clearTimeout: () => {},
    setTimeout: () => 0,
    console: { error() {} },
    Number,
  };
  vm.createContext(lctx);
  vm.runInContext(loaderCode + '\nthis._load = _loadMcpConnections;', lctx);
  return { lctx, hostsSeen, calls };
}

const okResponse = (hosts) => () =>
  Promise.resolve({
    ok: true,
    json: () => Promise.resolve({ connections: [], inline_image_hosts: hosts }),
  });

(async function slowOlderLoadCannotOverwriteANewerOne() {
  let releaseOld;
  const old = () =>
    new Promise((resolve) => {
      releaseOld = () => resolve(okResponse(['stale.example'])());
    });
  const { lctx, hostsSeen } = await runLoader([old, okResponse(['fresh.example'])]);
  const first = lctx._load();
  await lctx._load();
  releaseOld();
  await first;
  assert.strictEqual(
    JSON.stringify(hostsSeen),
    '[["fresh.example"]]',
    'only the newest load may set the hosts',
  );
})();

(async function failedRefreshStopsTrustingEveryHost() {
  const failing = () => Promise.resolve({ ok: false });
  const throwing = () => Promise.reject(new Error('offline'));
  for (const response of [failing, throwing]) {
    const { lctx, hostsSeen } = await runLoader([response]);
    await lctx._load();
    assert.strictEqual(
      JSON.stringify(hostsSeen),
      '[[]]',
      'a failed refresh must clear the trusted hosts',
    );
  }
})();

(async function aSupersededFailureDoesNotClearNewerHosts() {
  let failOld;
  const old = () =>
    new Promise((_, reject) => {
      failOld = () => reject(new Error('late'));
    });
  const { lctx, hostsSeen } = await runLoader([old, okResponse(['fresh.example'])]);
  const first = lctx._load();
  await lctx._load();
  failOld();
  await first;
  assert.strictEqual(JSON.stringify(hostsSeen), '[["fresh.example"]]');
})();

(function connectionsHelpTextStatesTheTrust() {
  const html = fs.readFileSync(path.join(__dirname, '..', 'static', 'mcp_add_modal.js'), 'utf8');
  const text = html.replace(/\s+/g, ' ');
  for (const phrase of [
    'supply images for chat',
    'GET only',
    'no credentials',
  ]) {
    assert.ok(text.includes(phrase), `MCP panel must disclose: ${phrase}`);
  }
})();

(function altTextCannotBreakOutOfAttribute() {
  const out = render('![a" onerror="x](/api/files/r/f.png)');
  assert.ok(!/alt="a" onerror/.test(out), `alt broke out of its attribute: ${out}`);
  assert.ok(out.includes('&quot;'), out);
})();

(function jiraKeyInAltDoesNotCorruptTag() {
  ctx.window.GATOR_JIRA_URL = 'https://jira.example';
  const out = render('![PROJ-123 diagram](/api/files/r/f.png)');
  assert.ok(!/alt="[^"]*<a /.test(out), `Jira autolink leaked into alt: ${out}`);
  ctx.window.GATOR_JIRA_URL = undefined;
})();

(function plainMarkdownLinkUnchanged() {
  const out = render('[doc](https://example.com/a)');
  assert.ok(out.includes('<a href="https://example.com/a"'), out);
  assert.ok(!out.includes('<img'), out);
})();

// ── Broken-image UX wiring (source inspection; no DOM in this harness) ─────────

(function loadingPlaceholderIsClearedOnLoad() {
  assert.ok(render('![x](/api/files/r/f.png)').includes('chat-inline-img-wrap is-loading'));
  assert.ok(
    /document\.addEventListener\(\s*'load'[\s\S]{0,400}?remove\('is-loading'\)[\s\S]{0,40}?,\s*true,?\s*\)/.test(
      source,
    ),
    'app.js must clear is-loading from a capture-phase load listener',
  );
})();

(function brokenImageHandlerIsDelegatedAndCspSafe() {
  assert.ok(
    /document\.addEventListener\(\s*'error'[\s\S]{0,400}?,\s*true,?\s*\)/.test(source),
    "app.js must register a capture-phase document 'error' listener for inline images",
  );
  const rendered = slice('const INLINE_IMAGE_HOSTS', '\n// ── end inline images');
  assert.ok(!/onerror\s*=/.test(rendered), 'inline onerror attribute is blocked by CSP');
  assert.ok(rendered.includes('chat-img-broken'), 'broken-image card class missing');
  assert.ok(!rendered.includes('Retry'), 'expired images cannot be retried');
  assert.ok(!rendered.includes('Open link'), 'expired links do not open');
})();

console.log('ok');
