// Skills "+ Add" pane: four-door picker, one step per door, review card,
// install states, and Done / Failed cards. Same harness as
// marketplace_p0_dom_render.test.js: a small DOM shim, functions pulled out of
// marketplace-pane.js and run in vm.
//
// The Add tab is a state machine held in module state (_addFlow). These tests
// drive it the way the user does: open the tab, click a picker row, type a
// link, click Review, tick the trust box, click Install.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'marketplace-pane.js'),
  'utf8',
);

function fnSource(name) {
  const re = new RegExp('(?:async\\s+)?function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n  \\}');
  const match = source.match(re);
  assert(match, name + ' not found in marketplace-pane.js');
  return match[0];
}

// ── Minimal DOM shim ─────────────────────────────────────────────────────
function makeDom() {
  const domState = { activeElement: null };
  let docKeydown = null;

  class FakeEl {
    constructor(tag) {
      this.tag = tag;
      this._textContent = '';
      this.className = '';
      this.dataset = {};
      this.children = [];
      this._attrs = {};
      this.disabled = false;
      this.title = '';
      this.id = '';
      this.value = '';
      this.type = '';
      this.checked = false;
      this.style = { cssText: '', display: '' };
      this._listeners = {};
      this.isConnected = true;
    }
    appendChild(child) {
      this.children.push(child);
      return child;
    }
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      return child;
    }
    get firstChild() {
      return this.children[0] || null;
    }
    setAttribute(k, v) {
      this._attrs[k] = v;
    }
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null;
    }
    addEventListener(type, fn) {
      (this._listeners[type] = this._listeners[type] || []).push(fn);
    }
    removeEventListener() {}
    fire(type, ev) {
      (this._listeners[type] || []).forEach((fn) => fn(ev || {}));
    }
    focus() {
      domState.activeElement = this;
    }
    remove() {
      this._removed = true;
    }
    contains(el) {
      if (el === this) return true;
      return this.children.some((c) => c.contains && c.contains(el));
    }
    set textContent(v) {
      this._textContent = String(v == null ? '' : v);
      this.children = [];
    }
    get textContent() {
      if (this.children.length) return this.children.map((c) => c.textContent).join('');
      return this._textContent;
    }
    // Shallow querySelector(All): finds by class token or [attr="val"].
    _match(sel) {
      const m = /^\.([\w-]+)$/.exec(sel);
      if (m) return (this.className || '').split(/\s+/).includes(m[1]);
      const a = /^\[([\w-]+)="([^"]*)"\]$/.exec(sel);
      if (a) return this._attrs[a[1]] === a[2];
      return false;
    }
    querySelector(sel) {
      const all = this.querySelectorAll(sel);
      return all[0] || null;
    }
    querySelectorAll(sel) {
      const out = [];
      const walk = (node) => {
        for (const c of node.children) {
          if (c._match && c._match(sel)) out.push(c);
          if (c.children) walk(c);
        }
      };
      walk(this);
      return out;
    }
  }

  const bodyEl = new FakeEl('body');
  const document = {
    createElement: (tag) => new FakeEl(tag),
    getElementById: () => null,
    querySelector: (sel) =>
      domState.openDialog && sel.includes('.' + domState.openDialog) ? {} : null,
    createTextNode(text) {
      const el = new FakeEl('#text');
      el._textContent = String(text);
      return el;
    },
    body: bodyEl,
    get activeElement() {
      return domState.activeElement;
    },
    set activeElement(el) {
      domState.activeElement = el;
    },
    addEventListener(type, fn, capture) {
      if (type === 'keydown' && capture) docKeydown = fn;
    },
    removeEventListener(type, fn, capture) {
      if (type === 'keydown' && capture && docKeydown === fn) docKeydown = null;
    },
    dispatchEscape() {
      const e = {
        key: 'Escape',
        _stopped: false,
        _prevented: false,
        stopPropagation() {
          this._stopped = true;
        },
        preventDefault() {
          this._prevented = true;
        },
      };
      if (docKeydown) docKeydown(e);
      return e;
    },
    hasKeydown() {
      return docKeydown !== null;
    },
  };

  return { document, domState, bodyEl };
}

function allText(el) {
  if (!el) return [];
  const texts = [];
  if (!el.children || el.children.length === 0) {
    if (el.textContent) texts.push(el.textContent);
  }
  for (const c of el.children || []) texts.push(...allText(c));
  return texts;
}
function allClasses(el) {
  if (!el) return [];
  const classes = [];
  if (el.className) classes.push(...el.className.split(/\s+/).filter(Boolean));
  for (const c of el.children || []) classes.push(...allClasses(c));
  return classes;
}
function findAllByClass(el, cls, out) {
  out = out || [];
  if (!el) return out;
  if ((el.className || '').split(/\s+/).includes(cls)) out.push(el);
  for (const c of el.children || []) findAllByClass(c, cls, out);
  return out;
}
function findByClass(el, cls) {
  return findAllByClass(el, cls)[0] || null;
}
function findByAttr(el, attr, val) {
  if (!el) return null;
  if (el._attrs[attr] === val) return el;
  for (const c of el.children || []) {
    const f = findByAttr(c, attr, val);
    if (f) return f;
  }
  return null;
}
function findByText(el, text) {
  if (!el) return null;
  if (!el.children.length && el.textContent === text) return el;
  for (const c of el.children || []) {
    const f = findByText(c, text);
    if (f) return f;
  }
  return null;
}
function countByClass(el, cls) {
  return findAllByClass(el, cls).length;
}

// Typing fires "input", which is what stores the link.
function type(content, value) {
  const input = findByClass(content, 'mp-add-link-input');
  input.value = value;
  input.fire('input');
}
// ── Context builder ──────────────────────────────────────────────────────
// Pulls the Add-flow functions out of the IIFE and wires the module state they
// read (_addFlow, _installed, ...) so they run as in the page.
function makeCtx(dom, overrides) {
  const ctx = vm.createContext(
    Object.assign(
      {
        document: dom.document,
        console,
        Set,
        Map,
        Array,
        Object,
        String,
        Number,
        Boolean,
        JSON,
        Math,
        Date,
        encodeURIComponent,
        setTimeout: (fn) => fn(),
        refresh: () => {},
        _desktopPickers: () => true,
        window: {
          SkillSharing: {
            extractLink: (text) => (/ai-gator-skill:\/\/\S+/.exec(text) || [''])[0],
            openLinkReview: () => {},
          },
        },
      },
      overrides || {},
    ),
  );
  const names = [
    '_emptyAddFlow',
    '_resetAddFlow',
    '_redrawAdd',
    '_pickDoor',
    '_renderAdd',
    '_renderPicker',
    '_renderLinkStep',
    '_renderFileStep',
    '_renderWriteStep',
    '_renderReviewCard',
    '_renderDoneCard',
    '_addBack',
    '_addBusy',
    '_addErrorRow',
    '_addOrphanChoice',
    '_linkKindFor',
    '_reviewLink',
    '_reviewSharedLink',
    '_postWithApproval',
    '_consentPayload',
    '_orphanReady',
    '_installFromReview',
    '_installLocalPicked',
    '_writeSkill',
    '_writeReady',
    '_installFromReview',
    '_addInstallResult',
    '_addLocalResult',
    '_addStatusChip',
    '_addProgressBar',
    '_addEscape',
    '_markInstalledSkill',
    '_installLocalPicked',
    '_errorMessage',
    '_isBundleContainer',
    '_chooseWriteFile',
    '_loadWriteFile',
    '_installUrlPlugin',
    '_uninstall',
    '_applyPendingHighlight',
    '_findInstalledRow',
  ];
  // Provide module state the extracted functions read.
  vm.runInContext('var _addFlow = null;', ctx);
  vm.runInContext('var _addHost = null;', ctx);
  vm.runInContext('var _installed = [];', ctx);
  vm.runInContext('var _pendingHighlight = null;', ctx);
  vm.runInContext('var _activeTab = "add";', ctx);
  const icons = source.match(/const _ADD_ICONS = \{[\s\S]*?\n  \};/);
  assert(icons, '_ADD_ICONS not found in marketplace-pane.js');
  vm.runInContext(icons[0].replace('const', 'var'), ctx);
  for (const name of names) {
    const body =
      '(function(){ try { ' +
      fnSource(name) +
      '; if (typeof ' +
      name +
      ' !== "undefined") this["' +
      name +
      '"] = ' +
      name +
      '; } catch(e) { this.__missing = (this.__missing||[]).concat("' +
      name +
      '"); } }).call(this);';
    try {
      vm.runInContext(body, ctx);
    } catch (_) {
      /* collected by the source checks instead */
    }
  }
  return ctx;
}

// Every function the Add redesign introduces must exist at all.
const REQUIRED = [
  '_emptyAddFlow',
  '_renderPicker',
  '_renderLinkStep',
  '_renderFileStep',
  '_renderWriteStep',
  '_renderReviewCard',
  '_renderDoneCard',
  '_linkKindFor',
  '_reviewLink',
  '_installFromReview',
  '_addEscape',
  '_markInstalledSkill',
  '_onAddKeydown',
];
for (const name of REQUIRED) {
  assert(
    new RegExp('function ' + name + '\\(').test(source),
    name + ' must exist in marketplace-pane.js',
  );
}

assert(
  source.includes("document.addEventListener('keydown', _onAddKeydown, true)"),
  'mount() registers the Escape handler',
);

// ── Picker ───────────────────────────────────────────────────────────────
{
  const dom = makeDom();
  const ctx = makeCtx(dom);
  const content = dom.document.createElement('div');

  // Desktop app: all four rows, each with a tile + label + one-line blurb.
  ctx._resetAddFlow(null, { desktop: true });
  ctx._renderAdd(content);
  const rows = findAllByClass(content, 'mp-add-opt');
  assert.strictEqual(rows.length, 4, 'four picker rows in the desktop app');
  const labels = allText(content);
  for (const label of ['GitHub link', 'File or folder', 'Shared with you', 'Write your own']) {
    assert(labels.includes(label), 'picker row "' + label + '"');
  }
  assert(labels.includes('Pick how you want to start'), 'picker subline');
  assert(labels.includes('A skill or plugin from a repo or folder on GitHub'), 'GitHub row blurb');
  assert(labels.includes('A .zip, .skill or folder on this computer'), 'file row blurb');
  assert(labels.includes('A link someone sent you'), 'shared row blurb');
  assert(labels.includes('Describe it in plain words, no code'), 'write row blurb');
  // Each row opens its step.
  const githubRow = rows.find((r) => r.dataset.addDoor === 'github');
  assert(githubRow, 'GitHub row is addressable');
  githubRow.fire('click');
  assert.strictEqual(ctx._addFlow.door, 'github', 'clicking a row opens that step');

  // Browser: no File or folder row (the picker is an app capability).
  const browser = dom.document.createElement('div');
  ctx._resetAddFlow(null, { desktop: false });
  ctx._renderAdd(browser);
  const bRows = findAllByClass(browser, 'mp-add-opt');
  assert.strictEqual(bRows.length, 3, 'browser hides File or folder');
  assert(!allText(browser).includes('File or folder'), 'File or folder is gone in the browser');
}

// ── Link step: Review → card → Install ───────────────────────────────────
(async () => {
  {
    const dom = makeDom();
    const posted = [];
    const asked = [];
    let approve = false;
    const ctx = makeCtx(dom, {
      _confirmPermissions: async (title) => {
        asked.push(title);
        return approve;
      },
      _postJson: async (url, payload) => {
        posted.push({ url, payload });
        if (url === '/api/marketplace/preview') {
          return {
            resp: { ok: true, status: 200 },
            body: {
              skill_id: 'quarterly-report',
              name: 'Quarterly report builder',
              description: 'Turns a spreadsheet into a one-page summary.',
              files_count: 6,
              total_size: 6 * 1024 * 1024,
              warnings: [],
              orphans: [],
              is_plugin: false,
            },
          };
        }
        if (!payload.consent) {
          return {
            resp: { ok: true, status: 200 },
            body: { ok: false, consent_required: true, summary: { digest: 'abc123' } },
          };
        }
        return {
          resp: { ok: true, status: 200 },
          body: { ok: true, skill_id: 'quarterly-report' },
        };
      },
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);

    const input = findByClass(content, 'mp-add-link-input');
    assert(input, 'GitHub link step has a mono input');
    assert.strictEqual(
      input.placeholder,
      'https://github.com/owner/repo/tree/main/my-skill-or-plugin',
      'placeholder matches the mock',
    );
    const reviewBtn = findByText(content, 'Review');
    assert(reviewBtn, 'primary button says Review, not Fetch');
    assert(!allText(content).includes('Fetch'), 'no Fetch anywhere');

    input.value = 'https://github.com/acme/finance-skills/tree/main/quarterly-report';
    input.fire('input');
    await ctx._reviewLink();

    assert.strictEqual(posted[0].url, '/api/marketplace/preview', 'Review previews the URL');
    assert.strictEqual(posted[0].payload.url, input.value, 'the typed URL is sent');
    const card = findByClass(content, 'mp-add-review');
    assert(card, 'review card renders after Review');
    const cardText = allText(content);
    assert(cardText.includes('Quarterly report builder'), 'card shows the skill name');
    assert(cardText.includes('Unverified source'), 'amber Unverified source chip');
    assert(
      cardText.some((t) => t.includes('This skill can run code on your machine.')),
      'the trust warning sentence',
    );
    assert(
      cardText.some((t) => t.includes('Will install') && t.includes('6 files')),
      'file/size summary',
    );
    // After the card appears Review is a plain button and Install is the only primary.
    const reviewAfter = findByText(content, 'Review');
    assert(!/btn-primary/.test(reviewAfter.className), 'Review is no longer primary');
    const install = findByText(content, 'Install');
    assert(install, 'Install button appears');
    assert(/btn-primary/.test(install.className), 'Install is the primary');
    assert(install.disabled === true, 'Install is off until the trust box is ticked');

    // Tick trust → Install enabled.
    const trust = findByClass(content, 'mp-add-trust');
    assert(trust, 'I trust this source box');
    const box = trust.children[0];
    box.checked = true;
    box.fire('change');
    assert.strictEqual(install.disabled, false, 'trust tick enables Install');

    // Declining the permission dialog installs nothing and keeps the card.
    await ctx._installFromReview();
    const installs = () => posted.filter((p) => p.url === '/api/marketplace/install');
    assert.strictEqual(asked.length, 1, 'the permission dialog is shown before installing');
    assert.strictEqual(installs().length, 1);
    assert(!installs()[0].payload.consent, 'the first call does not consent for the user');
    assert.strictEqual(ctx._addFlow.status, 'ready');
    assert(findByClass(content, 'mp-add-review'), 'the card is still up');
    assert.strictEqual(
      findByClass(content, 'mp-add-trust').children[0].checked,
      true,
      'the trust tick survives',
    );

    approve = true;
    await ctx._installFromReview();
    const installPost = installs()[2];
    assert(installPost, 'Install posts again once approved');
    assert.strictEqual(installPost.payload.consent, true, 'install carries consent');
    assert.strictEqual(installPost.payload.digest, 'abc123', 'and the approved digest');
    assert.strictEqual(installPost.payload.skill_id, 'quarterly-report');
    const done = findByClass(content, 'mp-add-done');
    assert(done, 'Done card replaces the review card in place');
    const doneText = allText(content);
    assert(doneText.includes('Installed'), 'green Installed chip');
    assert(doneText.includes('Ready to use. Type / in chat to pick it.'), 'ready sentence');
    assert(findByText(content, 'View in Installed'), 'View in Installed button');
    assert(findByText(content, 'Add another'), 'Add another button');
    assert(!doneText.some((t) => t.includes('file 1 of')), 'no "file N of M" text');
  }

  // ── Error chip: field keeps what was typed ─────────────────────────────
  {
    const dom = makeDom();
    const ctx = makeCtx(dom, {
      // The preview route refuses an address that is not a repo.
      _postJson: async () => ({ resp: { ok: false, status: 400 }, body: { detail: 'bad url' } }),
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    const input = findByClass(content, 'mp-add-link-input');
    input.value = 'https://example.com/skills';
    input.fire('input');
    await ctx._reviewLink();
    const chip = findByClass(content, 'mp-add-chip');
    assert(chip, 'error shows a status chip');
    assert(chip.textContent.includes('Not recognised'), 'chip word is "Not recognised"');
    assert(allText(content).includes('bad url'), "the route's own sentence under the field");
    assert.strictEqual(input.value, 'https://example.com/skills', 'the field keeps what was typed');
  }

  // Shared step: its own placeholder and "Not a Gator share link" error.
  {
    const dom = makeDom();
    const ctx = makeCtx(dom);
    ctx._resetAddFlow('shared', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    const input = findByClass(content, 'mp-add-link-input');
    assert.strictEqual(input.placeholder, 'ai-gator-skill://…', 'shared placeholder');
    assert(findByText(content, 'Review'), 'shared step has its own Review');
    input.value = 'https://gator.example/s/7f3k2q9x';
    input.fire('input');
    await ctx._reviewLink();
    assert(
      allText(content).includes("That isn't a Gator share link. It starts with ai-gator-skill://"),
      'shared Not recognised sentence',
    );
  }

  // ── Failed install stays on the card, passes detail through verbatim ────
  {
    const dom = makeDom();
    let detail = 'The repository is private. Ask the owner for access.';
    const ctx = makeCtx(dom, {
      _postJson: async (url) => {
        if (url === '/api/marketplace/preview') {
          return {
            resp: { ok: true, status: 200 },
            body: {
              skill_id: 'a',
              name: 'A',
              files_count: 1,
              total_size: 100,
              warnings: [],
              orphans: [],
            },
          };
        }
        return { resp: { ok: false, status: 400 }, body: { detail } };
      },
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b/tree/main/c');
    await ctx._reviewLink();
    findByClass(content, 'mp-add-trust').children[0].checked = true;
    await ctx._installFromReview();
    const card = findByClass(content, 'mp-add-review');
    assert(card, 'the card stays on failure');
    assert(findByText(content, 'Install failed'), 'red Install failed chip');
    assert(allText(content).includes(detail), 'the route detail is shown verbatim');
    assert(findByText(content, 'Try again'), 'primary becomes Try again');
    assert(findByText(content, 'Cancel'), 'Cancel still there');
    assert(
      !allText(content).some((t) => t.includes('Something went wrong')),
      'no fixed bucket sentence',
    );
  }

  // ── Escape is inert while installing ───────────────────────────────────
  {
    const dom = makeDom();
    let release;
    const gate = new Promise((r) => {
      release = r;
    });
    const ctx = makeCtx(dom, {
      _confirmPermissions: async () => true,
      _postJson: async (url, payload) => {
        if (url === '/api/marketplace/preview') {
          return {
            resp: { ok: true, status: 200 },
            body: {
              skill_id: 'a',
              name: 'A',
              files_count: 1,
              total_size: 100,
              warnings: [],
              orphans: [],
            },
          };
        }
        if (!payload.consent) {
          return { resp: { ok: true, status: 200 }, body: { consent_required: true } };
        }
        await gate;
        return { resp: { ok: true, status: 200 }, body: { ok: true, skill_id: 'a' } };
      },
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b/tree/main/c');
    await ctx._reviewLink();
    findByClass(content, 'mp-add-trust').children[0].checked = true;
    const installPromise = ctx._installFromReview();
    await new Promise(setImmediate);
    // The pane registers this in mount(), which the sandbox does not run.
    dom.document.addEventListener('keydown', ctx._addEscape, true);
    // Installing: the button reads "Installing…", chip + indeterminate bar show.
    assert(findByText(content, 'Installing…'), 'button reads Installing…');
    assert(findByText(content, 'Installing'), 'a pulsing Installing chip');
    assert(findByClass(content, 'mp-add-progress'), 'an indeterminate progress bar');
    // Escape during install goes nowhere.
    dom.document.dispatchEscape();
    assert.strictEqual(ctx._addFlow.door, 'github', 'Escape is inert while installing');
    assert(findByClass(content, 'mp-add-review'), 'the card is still up');
    release();
    await installPromise;
    // On Done, Escape returns to the picker (does not close the pane).
    dom.document.dispatchEscape();
    assert.strictEqual(ctx._addFlow.door, null, 'Escape on Done goes back to the picker');
  }

  // ── Nothing says "Installing" until the user approves ───────────────────
  {
    const dom = makeDom();
    const posted = [];
    let answer;
    let release;
    const gate = new Promise((r) => {
      release = r;
    });
    const ctx = makeCtx(dom, {
      _confirmPermissions: () =>
        new Promise((r) => {
          answer = r;
        }),
      _postJson: async (url, payload) => {
        posted.push({ url, payload });
        if (url === '/api/marketplace/preview') {
          return {
            resp: { ok: true, status: 200 },
            body: {
              skill_id: 'a',
              name: 'A',
              files_count: 1,
              total_size: 100,
              warnings: ['overwrite'],
              orphans: ['old_helper.py'],
            },
          };
        }
        if (!payload.consent) {
          return {
            resp: { ok: true, status: 200 },
            body: { consent_required: true, summary: { digest: 'abc123' } },
          };
        }
        await gate;
        return { resp: { ok: true, status: 200 }, body: { ok: true, skill_id: 'a' } };
      },
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b/tree/main/c');
    await ctx._reviewLink();
    dom.document.addEventListener('keydown', ctx._addEscape, true);
    const box = () => findByClass(content, 'mp-add-trust').children[0];
    const radios = () =>
      findByClass(content, 'mp-add-orphans')
        .children.filter((c) => c.tag === 'label')
        .map((c) => c.children[0]);
    box().checked = true;
    box().fire('change');
    radios()[1].checked = true;
    radios()[1].fire('change');

    const assertWaiting = () => {
      const waiting = findByText(content, 'Waiting for approval');
      assert(waiting && waiting.disabled, 'the button reads Waiting for approval and is off');
      assert(!findByText(content, 'Installing'), 'no Installing chip before approval');
      assert(!findByText(content, 'Installing…'), 'no Installing… before approval');
      assert(!findByClass(content, 'mp-add-progress'), 'no progress bar before approval');
      assert(findByText(content, 'Cancel').disabled, 'Cancel locked');
      assert(box().disabled, 'trust box locked');
      assert(
        radios().every((r) => r.disabled),
        'orphan choice locked',
      );
      assert(findByClass(content, 'mp-add-link-input').disabled, 'link field locked');
      assert(findByText(content, 'Review').disabled, 'Review locked');
      assert(findByClass(content, 'mp-add-back').disabled, 'Back locked');
    };

    const cancelled = ctx._installFromReview();
    await new Promise(setImmediate);
    assertWaiting();
    findByClass(content, 'mp-add-back').fire('click');
    dom.document.dispatchEscape();
    assert.strictEqual(ctx._addFlow.door, 'github', 'Back and Escape are inert while waiting');
    answer(false);
    await cancelled;
    assert.strictEqual(ctx._addFlow.status, 'ready', 'cancel returns to the card');
    assert.strictEqual(box().checked, true, 'trust tick intact');
    assert.strictEqual(radios()[1].checked, true, 'Delete choice intact');
    assert.strictEqual(findByText(content, 'Install').disabled, false);

    const approved = ctx._installFromReview();
    await new Promise(setImmediate);
    answer(true);
    await new Promise(setImmediate);
    assert(findByText(content, 'Installing…'), 'Installing… only after approval');
    assert(findByText(content, 'Installing'), 'Installing chip after approval');
    assert(findByClass(content, 'mp-add-progress'), 'progress bar after approval');
    release();
    await approved;
    assert(findByClass(content, 'mp-add-done'), 'done card');
    assert.strictEqual(posted[posted.length - 1].payload.orphan_resolution, 'delete');
  }

  // Same for File or folder.
  {
    const dom = makeDom();
    let answer;
    let release;
    const gate = new Promise((r) => {
      release = r;
    });
    const ctx = makeCtx(dom, {
      window: {
        gatorShell: {
          pickLocalSkill: async () => ({ kind: 'zip', name: 'my-skill.zip', b64: '' }),
        },
      },
      _confirmPermissions: () =>
        new Promise((r) => {
          answer = r;
        }),
      _postJson: async (url, payload) => {
        if (!payload.consent) {
          return {
            resp: { ok: true, status: 200 },
            body: { consent_required: true, summary: { digest: 'abc123' } },
          };
        }
        await gate;
        return { resp: { ok: true, status: 200 }, body: { ok: true, skill_id: 'a' } };
      },
    });
    ctx._resetAddFlow('file', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);

    const cancelled = ctx._installLocalPicked('folder');
    await new Promise(setImmediate);
    const waiting = findByText(content, 'Waiting for approval');
    assert(waiting && waiting.disabled, 'the chosen button reads Waiting for approval');
    assert(findByText(content, 'Choose file').disabled, 'the other button is locked');
    assert(findByClass(content, 'mp-add-back').disabled, 'Back locked');
    assert(!findByText(content, 'Installing'), 'no Installing chip before approval');
    assert(!findByClass(content, 'mp-add-progress'), 'no progress bar before approval');
    answer(false);
    await cancelled;
    assert.strictEqual(findByText(content, 'Choose folder').disabled, false, 'buttons come back');

    const approved = ctx._installLocalPicked('zip');
    await new Promise(setImmediate);
    answer(true);
    await new Promise(setImmediate);
    assert(findByText(content, 'Installing'), 'Installing chip after approval');
    assert(findByClass(content, 'mp-add-progress'), 'progress bar after approval');
    release();
    await approved;
    assert(findByClass(content, 'mp-add-done'), 'done card');
  }

  // ── Overwrite: the orphan choice only exists when files would be dropped ─
  for (const orphans of [[], ['old_helper.py', '<img src=x>.md']]) {
    const dom = makeDom();
    const posted = [];
    const ctx = makeCtx(dom, {
      _confirmPermissions: async () => false,
      _postJson: async (url, payload) => {
        posted.push({ url, payload });
        if (url === '/api/marketplace/preview') {
          return {
            resp: { ok: true, status: 200 },
            body: {
              skill_id: 'a',
              name: 'A',
              files_count: 1,
              total_size: 100,
              warnings: ['overwrite'],
              orphans,
            },
          };
        }
        return { resp: { ok: true, status: 200 }, body: { consent_required: true } };
      },
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b/tree/main/c');
    await ctx._reviewLink();
    assert(findByText(content, 'Already installed'), 'the overwrite note stays');
    const box = findByClass(content, 'mp-add-trust').children[0];
    box.checked = true;
    box.fire('change');
    assert.strictEqual(
      findByText(content, 'Install').disabled,
      false,
      'trust alone enables Install',
    );
    const choice = findByClass(content, 'mp-add-orphans');
    await ctx._installFromReview();
    const sent = posted.find((p) => p.url === '/api/marketplace/install').payload;
    if (!orphans.length) {
      assert(!choice, 'no orphan choice without orphans');
      assert(!('orphan_resolution' in sent));
    } else {
      assert(choice, 'orphan choice with orphans');
      const list = findByClass(choice, 'mp-add-orphan-list');
      assert.deepStrictEqual(
        list.children.map((li) => li.textContent),
        orphans,
        'the dropped files are listed as text',
      );
      const keep = choice.children.filter((c) => c.tag === 'label')[0].children[0];
      assert.strictEqual(keep.value, 'keep');
      assert.strictEqual(keep.checked, true, 'Keep them on disk is preselected');
      assert.strictEqual(sent.orphan_resolution, 'keep');
    }
  }

  // ── Escape does nothing while the pane is not on screen ─────────────────
  for (const door of [null, 'github']) {
    const dom = makeDom();
    const ctx = makeCtx(dom);
    ctx._resetAddFlow(door, { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    content.closest = (sel) => (sel === '.hidden' ? {} : null); // drawer closed
    dom.document.addEventListener('keydown', ctx._addEscape, true);
    const e = dom.document.dispatchEscape();
    assert.strictEqual(e._stopped, false, 'Escape reaches the rest of the app');
    assert.strictEqual(e._prevented, false);
    assert.strictEqual(ctx._addFlow.door, door, 'the step is kept for next time');
  }

  const preview = {
    skill_id: 'a',
    name: 'A',
    files_count: 1,
    total_size: 100,
    warnings: [],
    orphans: [],
  };
  const ok = (body) => ({ resp: { ok: true, status: 200 }, body });
  const refused = (detail) => ({ resp: { ok: false, status: 400 }, body: { detail } });

  // ── Install uses the link that was reviewed ─────────────────────────────
  {
    const dom = makeDom();
    const posted = [];
    const ctx = makeCtx(dom, {
      _confirmPermissions: async () => false,
      _postJson: async (url, payload) => {
        posted.push({ url, payload });
        return url === '/api/marketplace/preview' ? ok(preview) : ok({ consent_required: true });
      },
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b/tree/main/reviewed');
    await ctx._reviewLink();
    type(content, 'https://github.com/x/y/tree/main/other');
    await ctx._installFromReview();
    const sent = posted.find((p) => p.url === '/api/marketplace/install').payload;
    assert.strictEqual(sent.install_url, 'https://github.com/a/b/tree/main/reviewed');
  }

  // ── A failed bundle install says so ─────────────────────────────────────
  for (const failure of [
    async () => refused('No room left'),
    async () => {
      throw new Error('offline');
    },
  ]) {
    const dom = makeDom();
    const alerts = [];
    const ctx = makeCtx(dom, {
      _showAlert: (msg, kind) => alerts.push([msg, kind]),
    });
    ctx._postWithApproval = failure;
    await ctx._installUrlPlugin('p', 'https://github.com/a/b', { name: 'P' });
    assert.strictEqual(alerts.length, 1, 'one error alert');
    assert.strictEqual(alerts[0][1], 'error');
    assert(/No room left|offline/.test(alerts[0][0]), alerts[0][0]);
  }

  // ── A file install finishes MCP setup and reports MCP errors ────────────
  for (const [extra, handled] of [
    [{}, false],
    [{ mcp_error: 'uv is missing' }, true],
    [{ mcp_connection_ids: ['c1'] }, true],
    [{ commands: [{ name: 'x' }] }, true],
    [{ skill_ids: ['a__one'] }, true],
  ]) {
    const dom = makeDom();
    const outcomes = [];
    const registered = [];
    const ctx = makeCtx(dom, {
      _handleInstallOutcome: (okFlag, body) => outcomes.push(body),
      window: { registerUserSkill: (id) => registered.push(id) },
    });
    ctx._resetAddFlow('file', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    ctx._addLocalResult(ctx._addFlow, ok({ ok: true, skill_id: 'a', ...extra }), { name: 'A' });
    assert.strictEqual(outcomes.length, handled ? 1 : 0, JSON.stringify(extra));
    assert.deepStrictEqual(
      registered,
      extra.skill_ids ? [] : ['a'],
      'a bundle container gets no "/" row of its own',
    );
    assert(findByClass(content, 'mp-add-done'), 'done card');
  }

  // ── Object details read as their sentence ───────────────────────────────
  {
    const detail = { error: 'content_changed', message: 'The package changed.' };
    const dom = makeDom();
    const ctx = makeCtx(dom, { _postJson: async () => refused(detail) });
    const content = dom.document.createElement('div');

    ctx._resetAddFlow('github', { desktop: true });
    ctx._renderAdd(content);
    ctx._addFlow.preview = preview;
    ctx._addInstallResult(ctx._addFlow, refused(detail), preview);
    assert.strictEqual(ctx._addFlow.installError, 'The package changed.');

    ctx._resetAddFlow('file', { desktop: true });
    ctx._addLocalResult(ctx._addFlow, refused(detail), { name: 'A' });
    assert.strictEqual(ctx._addFlow.message, 'The package changed.');

    ctx._resetAddFlow('write', { desktop: true });
    await ctx._writeSkill({ name: 'n', description: '', instructions: 'i' });
    assert.strictEqual(ctx._addFlow.message, 'The package changed.');
  }

  // ── A late reply does not draw over another tab ─────────────────────────
  {
    const dom = makeDom();
    let answer;
    const ctx = makeCtx(dom, {
      _postJson: () =>
        new Promise((r) => {
          answer = r;
        }),
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b/tree/main/c');
    const pending = ctx._reviewLink();
    ctx._activeTab = 'installed';
    content.textContent = 'installed list';
    answer(ok(preview));
    await pending;
    assert.strictEqual(content.textContent, 'installed list');
    assert.strictEqual(ctx._addFlow.status, 'ready', 'the result waits on the Add tab');
  }

  // ── Write your own: drop a .md file, refuse anything else ───────────────
  {
    const dom = makeDom();
    const ctx = makeCtx(dom, {
      FileReader: class {
        readAsText(file) {
          this.onload({ target: { result: file.text } });
        }
      },
    });
    ctx._resetAddFlow('write', { desktop: true });
    ctx._addFlow.form = { name: 'n', description: '', instructions: '', upload: true };
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    const drop = (file) => {
      let prevented = false;
      const zone = findByClass(content, 'mp-add-drop');
      zone.fire('dragover', { preventDefault() {} });
      zone.fire('drop', {
        preventDefault() {
          prevented = true;
        },
        dataTransfer: { files: [file] },
      });
      assert(prevented, 'the browser does not open the file');
    };
    drop({ name: 'notes.txt', text: 'nope' });
    assert.strictEqual(ctx._addFlow.form.instructions, '');
    assert(allText(content).includes('Only .md files are supported.'));
    drop({ name: 'skill.MD', text: 'Do the thing' });
    assert.strictEqual(ctx._addFlow.form.instructions, 'Do the thing');
    assert(!allText(content).includes('Only .md files are supported.'), 'error cleared');
    assert(allText(content).includes('skill.MD'));
  }

  // ── Save skill posts once ───────────────────────────────────────────────
  {
    const dom = makeDom();
    let posts = 0;
    const answers = [];
    const ctx = makeCtx(dom, {
      _postJson: () => {
        posts += 1;
        return new Promise((r) => answers.push(r));
      },
    });
    ctx._resetAddFlow('write', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    const saved = ctx._addFlow.form;
    saved.name = 'n';
    saved.instructions = 'i';
    const first = ctx._writeSkill(saved);
    assert.strictEqual(findByText(content, 'Save skill').disabled, true, 'locked while saving');
    const second = ctx._writeSkill(saved);
    answers.forEach((answer) => answer(ok({ ok: true, skill_id: 'n' })));
    await Promise.all([first, second]);
    assert.strictEqual(posts, 1);
    await ctx._writeSkill(saved);
    assert.strictEqual(posts, 1, 'nothing more after Done');
  }

  // ── A plugin link opens the consent dialog, not the review card ─────────
  for (const leave of ['stay', 'back', 'tab', 'closed']) {
    const dom = makeDom();
    const opened = [];
    let answer;
    const ctx = makeCtx(dom, {
      _showUrlPluginConsentModal: (body, url) => opened.push(url),
      _postJson: () =>
        new Promise((r) => {
          answer = r;
        }),
    });
    ctx._resetAddFlow('github', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/plugin');
    const pending = ctx._reviewLink();
    if (leave === 'back') ctx._resetAddFlow(null);
    if (leave === 'tab') ctx._activeTab = 'installed';
    if (leave === 'closed') content.closest = (sel) => (sel === '.hidden' ? {} : null);
    answer(ok({ ...preview, is_plugin: true }));
    await pending;
    assert.strictEqual(opened.length, leave === 'stay' ? 1 : 0, leave);
    assert.strictEqual(ctx._addFlow.preview, null, 'no review card for a plugin');
    assert.strictEqual(ctx._addFlow.status, '', 'nothing left checking: ' + leave);
  }

  // ── Escape belongs to an open dialog ────────────────────────────────────
  for (const cls of ['mp-modal-overlay', 'confirm-modal-overlay', 'mcp-modal-overlay']) {
    const dom = makeDom();
    const ctx = makeCtx(dom);
    ctx._resetAddFlow('github', { desktop: true });
    ctx._renderAdd(dom.document.createElement('div'));
    dom.domState.openDialog = cls;
    dom.document.addEventListener('keydown', ctx._addEscape, true);
    const e = dom.document.dispatchEscape();
    assert.strictEqual(e._stopped, false, 'the dialog gets Escape: ' + cls);
    assert.strictEqual(ctx._addFlow.door, 'github', 'the step stays: ' + cls);
  }

  // ── A rejected request leaves a step the user can leave or retry ────────
  {
    const offline = async () => {
      throw new Error('offline');
    };
    const dom = makeDom();
    const ctx = makeCtx(dom, {
      _postJson: offline,
      _postWithApproval: null,
      window: { gatorShell: { pickLocalSkill: async () => ({ kind: 'zip', name: 'a.zip' }) } },
    });
    ctx._postWithApproval = offline; // makeCtx re-declares it from source
    const content = dom.document.createElement('div');
    const check = (message) => {
      assert.strictEqual(ctx._addBusy(ctx._addFlow), false, 'controls unlocked');
      assert(allText(content).includes(message), message);
    };

    ctx._resetAddFlow('github', { desktop: true });
    ctx._renderAdd(content);
    type(content, 'https://github.com/a/b');
    await ctx._reviewLink();
    check('offline');

    ctx._addFlow.preview = preview;
    await ctx._installFromReview();
    assert.strictEqual(ctx._addFlow.status, 'failed');
    assert.strictEqual(ctx._addFlow.installError, 'offline');
    assert.strictEqual(ctx._addBusy(ctx._addFlow), false);

    ctx._resetAddFlow('file', { desktop: true });
    ctx._renderAdd(content);
    await ctx._installLocalPicked('zip');
    check('offline');

    ctx._resetAddFlow('write', { desktop: true });
    ctx._renderAdd(content);
    await ctx._writeSkill({ name: 'n', description: '', instructions: 'i' });
    check('offline');
  }

  // ── Removing the skill just added clears its Done card ──────────────────
  for (const [removed, cleared] of [
    ['a', true],
    ['other', false],
  ]) {
    const dom = makeDom();
    const ctx = makeCtx(dom, {
      _showAlert: () => {},
      fetch: async () => ({ ok: true, json: async () => ({ ok: true }) }),
    });
    ctx._resetAddFlow('file', { desktop: true });
    ctx._addFlow.status = 'done';
    ctx._addFlow.doneSkillId = 'a';
    const pending = ctx._uninstall(removed);
    findByText(dom.bodyEl, 'Remove').fire('click');
    await pending;
    assert.strictEqual(ctx._addFlow.status !== 'done', cleared, removed);
  }

  // ── A plugin bundle row can be highlighted ──────────────────────────────
  assert(
    /mp-installed-plugin-bundle[^\n]*\n\s*row\.dataset\.skillId = skill\.id;/.test(source),
    'the bundle row carries the skill id "View in Installed" looks for',
  );

  // ── Local install failures say what went wrong ──────────────────────────
  {
    const dom = makeDom();
    const ctx = makeCtx(dom, {
      window: {
        gatorShell: {
          pickLocalSkill: async () => {
            throw new Error('no window');
          },
        },
      },
    });
    ctx._resetAddFlow('file', { desktop: true });
    const content = dom.document.createElement('div');
    ctx._renderAdd(content);
    await ctx._installLocalPicked('zip');
    assert(allText(content).includes('Could not open file dialog: no window'));
    ctx._addLocalResult(ctx._addFlow, refused('No SKILL.md in the archive'), { name: 'A' });
    assert.strictEqual(ctx._addFlow.error, 'Not a skill');
    assert(
      allText(content).includes(
        "We couldn't find a SKILL.md in that. A skill folder has one at its top.",
      ),
    );
  }

  // ── "View in Installed" marks the new row ───────────────────────────────
  {
    const dom = makeDom();
    const ctx = makeCtx(dom);
    const marked = [];
    const row = (id) => ({
      dataset: { skillId: id },
      classList: { add: (c) => marked.push([id, c]) },
    });
    ctx._pendingHighlight = 'b';
    ctx._applyPendingHighlight({ querySelectorAll: () => [row('a'), row('b')] });
    assert.deepStrictEqual(marked, [['b', 'mp-installed-row-new']]);
    assert.strictEqual(ctx._pendingHighlight, null, 'marked once');
  }

  // ── Permission dialog uses the normal buttons ───────────────────────────
  {
    const dom = makeDom();
    const ctx = vm.createContext({ document: dom.document, Date, Promise, Array });
    for (const name of ['_permissionLines', '_appendPermissionList', '_confirmPermissions']) {
      vm.runInContext(fnSource(name), ctx);
    }
    const answer = ctx._confirmPermissions('Install “A”?', { lines: [] }, 'Install');
    const cancel = findByText(dom.bodyEl, 'Cancel');
    const install = findByText(dom.bodyEl, 'Install');
    assert.strictEqual(cancel.className, 'btn-secondary');
    assert.strictEqual(install.className, 'btn-primary');
    install.fire('click');
    assert.strictEqual(await answer, true);
  }
})().then(
  () => {
    finished = true;
    console.log('marketplace_add_picker.test.js: ok');
  },
  (err) => {
    console.error(err);
    process.exit(1);
  },
);

let finished = false;
process.on('exit', () => {
  if (finished) return;
  console.error('marketplace_add_picker.test.js: stopped before the last assertion');
  process.exitCode = 1;
});
