'use strict';

// Share modal tests. jsdom is not available in this repo, so this uses the
// same approach as marketplace_p0_dom_render.test.js: a small DOM shim and the
// real source loaded through `vm`.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { test } = require('node:test');

const sourcePath = path.join(__dirname, '..', 'web', 'static', 'skill-sharing.js');
const source = fs.readFileSync(sourcePath, 'utf8');
const pure = require(sourcePath);

// ── DOM shim ──────────────────────────────────────────────────────────────

function makeDom() {
  const state = { activeElement: null, keydown: null };

  class FakeText {
    constructor(data) {
      this.tag = '#text';
      this.data = String(data);
      this.children = [];
      this.parent = null;
    }
    get textContent() {
      return this.data;
    }
    set textContent(v) {
      this.data = String(v == null ? '' : v);
    }
  }

  class FakeEl {
    constructor(tag) {
      this.tag = tag;
      this.className = '';
      this.children = [];
      this.parent = null;
      this._attrs = {};
      this._listeners = {};
      this.disabled = false;
      this.hidden = false;
      this.value = '';
      this.id = '';
      this.removed = false;
    }
    appendChild(child) {
      child.parent = this;
      this.children.push(child);
      return child;
    }
    get firstChild() {
      return this.children[0] || null;
    }
    setAttribute(k, v) {
      this._attrs[k] = String(v);
      if (k === 'class') this.className = String(v);
    }
    getAttribute(k) {
      return k in this._attrs ? this._attrs[k] : null;
    }
    addEventListener(type, fn) {
      (this._listeners[type] = this._listeners[type] || []).push(fn);
    }
    removeEventListener(type, fn) {
      this._listeners[type] = (this._listeners[type] || []).filter((f) => f !== fn);
    }
    focus() {
      state.activeElement = this;
    }
    remove() {
      this.removed = true;
      if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    }
    set textContent(v) {
      const s = String(v == null ? '' : v);
      this.children = [];
      if (s) this.appendChild(new FakeText(s));
    }
    get textContent() {
      return this.children.map((c) => c.textContent).join('');
    }
    querySelector(tag) {
      return find(this, (el) => el !== this && el.tag === tag);
    }
    click() {
      return fire(this, 'click');
    }
  }

  // Runs every listener of `type` on `el`, like the browser does, and hands
  // back the event so a test can look at preventDefault.
  function fire(el, type, props) {
    const e = Object.assign(
      {
        type,
        target: el,
        prevented: false,
        preventDefault() {
          this.prevented = true;
        },
        stopPropagation() {},
      },
      props,
    );
    (el._listeners[type] || []).slice().forEach((fn) => fn(e));
    return e;
  }

  const body = new FakeEl('body');
  const document = {
    body,
    createElement: (tag) => new FakeEl(tag),
    createElementNS: (ns, tag) => new FakeEl(tag),
    createTextNode: (text) => new FakeText(text),
    get activeElement() {
      return state.activeElement;
    },
    addEventListener(type, fn, capture) {
      if (type === 'keydown' && capture) state.keydown = fn;
    },
    removeEventListener(type, fn, capture) {
      if (type === 'keydown' && capture && state.keydown === fn) state.keydown = null;
    },
  };

  function key(k, shiftKey) {
    const e = {
      key: k,
      shiftKey: !!shiftKey,
      prevented: false,
      preventDefault() {
        this.prevented = true;
      },
      stopPropagation() {},
    };
    if (state.keydown) state.keydown(e);
    return e;
  }

  function walk(el, fn) {
    if (!el) return;
    fn(el);
    el.children.forEach((c) => walk(c, fn));
  }
  function find(root, pred) {
    let hit = null;
    walk(root, (el) => {
      if (!hit && el.tag !== '#text' && pred(el)) hit = el;
    });
    return hit;
  }
  function findAll(root, pred) {
    const hits = [];
    walk(root, (el) => {
      if (el.tag !== '#text' && pred(el)) hits.push(el);
    });
    return hits;
  }
  const hasClass = (el, cls) => el.className.split(' ').includes(cls);
  const byText = (root, text) => find(root, (el) => el.textContent === text);
  const byTag = (root, tag) => find(root, (el) => el.tag === tag);
  const byClass = (root, cls) => find(root, (el) => hasClass(el, cls));
  const allByClass = (root, cls) => findAll(root, (el) => hasClass(el, cls));

  return {
    document,
    state,
    key,
    fire,
    find,
    findAll,
    byText,
    byTag,
    byClass,
    allByClass,
    hasClass,
  };
}

function load(dom, extra) {
  const window = {};
  const ctx = vm.createContext(
    Object.assign({ window, document: dom.document, console, setTimeout, Promise }, extra || {}),
  );
  vm.runInContext(source, ctx);
  return window.SkillSharing;
}

const flush = () => new Promise((r) => setImmediate(r));

// A clock the test moves by hand, so the people-search debounce is exact.
function makeClock() {
  let now = 0;
  let nextId = 0;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      nextId += 1;
      timers.set(nextId, { fn, at: now + (ms || 0) });
      return nextId;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    tick(ms) {
      const end = now + ms;
      for (;;) {
        let next = null;
        timers.forEach((t, id) => {
          if (t.at <= end && (!next || t.at < next.t.at)) next = { id, t };
        });
        if (!next) break;
        timers.delete(next.id);
        now = next.t.at;
        next.t.fn();
      }
      now = end;
    },
  };
}

function defer() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

// ── parseEmails ───────────────────────────────────────────────────────────

test('module loads in the browser context and exposes window.SkillSharing', () => {
  const api = load(makeDom());
  assert.strictEqual(typeof api.openShareModal, 'function');
  assert.strictEqual(typeof api.parseEmails, 'function');
  assert.strictEqual(typeof api.shareErrorText, 'function');
});

test('parseEmails splits on commas, semicolons and whitespace', () => {
  const out = pure.parseEmails('a@x.com, b@x.com;c@x.com\n d@x.com\te@x.com');
  assert.deepStrictEqual(out.emails, ['a@x.com', 'b@x.com', 'c@x.com', 'd@x.com', 'e@x.com']);
  assert.deepStrictEqual(out.bad, []);
});

test('parseEmails lower-cases and drops duplicates and empties', () => {
  const out = pure.parseEmails(' A@X.com ,, a@x.com ;; B@x.com ');
  assert.deepStrictEqual(out.emails, ['a@x.com', 'b@x.com']);
});

test('parseEmails reports entries that are not addresses', () => {
  const out = pure.parseEmails('good@x.com, nobody, also@bad, <z@x.com>');
  assert.deepStrictEqual(out.emails, ['good@x.com']);
  assert.deepStrictEqual(out.bad, ['nobody', 'also@bad', '<z@x.com>']);
});

test('parseEmails of nothing gives empty lists', () => {
  assert.deepStrictEqual(pure.parseEmails('  ,; '), { emails: [], bad: [] });
  assert.deepStrictEqual(pure.parseEmails(undefined), { emails: [], bad: [] });
});

// ── shareErrorText ────────────────────────────────────────────────────────

test('shareErrorText covers the four response shapes', () => {
  assert.strictEqual(
    pure.shareErrorText({ ok: false }, { detail: { message: 'OneDrive is not connected.' } }),
    'OneDrive is not connected.',
  );
  assert.strictEqual(
    pure.shareErrorText({ ok: false }, { detail: 'Skill not found' }),
    'Skill not found',
  );
  assert.strictEqual(
    pure.shareErrorText({ ok: false }, { detail: [{ loc: ['body', 'people'], msg: 'bad' }] }),
    'Check the email addresses and try again.',
  );
  assert.strictEqual(
    pure.shareErrorText({ ok: false }, null),
    'Could not share this skill. Try again.',
  );
  assert.strictEqual(
    pure.shareErrorText({ ok: false }, { detail: { code: 'x' } }),
    'Could not share this skill. Try again.',
  );
});

// ── Share modal harness ───────────────────────────────────────────────────

const SKILL = 'weekly-report';
const clone = (x) => JSON.parse(JSON.stringify(x));
const json = (body, status) => ({
  resp: { ok: !status || status < 400, status: status || 200 },
  body,
});
const fail = (status, error, message) => json({ detail: { error, message } }, status);

const LOC_DEFAULT = {
  drive_id: 'b!me',
  folder_id: '',
  name: 'AI Gator Skills',
  path: ['OneDrive', 'AI Gator Skills'],
  web_url: '',
};
const LOC_RECENT = {
  drive_id: 'b!team',
  folder_id: 'f1',
  name: 'Team Skills',
  path: ['Contoso Team', 'Documents', 'Team Skills'],
  web_url: 'https://contoso.sharepoint.com/sites/team',
};
const LOCATIONS = { default: LOC_DEFAULT, recent: [LOC_RECENT], current: null };
const PRIVATE = { kind: 'private' };
const LIBRARY = { kind: 'library', name: 'Contoso Team', approx_count: 1200 };

function checkBody(audience, over) {
  return Object.assign(
    { ok: true, reason: '', can_write: true, location: null, audience, existing: null },
    over,
  );
}

const PUBLISHED = {
  message:
    'I shared a skill with you. Open it here: https://contoso-my.sharepoint.com/s/weekly-report',
  message_html: '<p>I shared a skill with you.</p>',
  web_url:
    'https://contoso-my.sharepoint.com/personal/me/Documents/AI%20Gator%20Skills/weekly-report',
  saved_path: ['OneDrive', 'AI Gator Skills', 'weekly-report'],
  ungranted: [],
  link: 'aigator://share?d=eyJkIjoiYWJjIiwiZiI6MX0',
  folder: {
    drive_id: 'b!me',
    folder_id: 'f9',
    name: 'weekly-report',
    web_url:
      'https://contoso-my.sharepoint.com/personal/me/Documents/AI%20Gator%20Skills/weekly-report',
  },
};
const PREVIEW = {
  title: 'Weekly Report',
  message:
    'I shared a skill with you. Open it here: (link added when you send)\nFolder: (link added when you send)',
};
const INVENTORY = {
  files: [
    { path: 'SKILL.md', size: 120 },
    { path: 'notes/ref.md', size: 2048 },
  ],
  skipped: [{ path: '.env', reason: 'hidden file' }],
  total_bytes: 2168,
  inventory_digest: 'inv-1',
};
const DRAFT = {
  drafts: [
    {
      id: 'd1',
      to: ['ann.lee@contoso.com'],
      subject: 'weekly-report',
      data: { draft_id: 'd1' },
    },
  ],
  unmatched: [],
};
const PEOPLE = [
  { name: 'Ann Lee', email: 'Ann.Lee@contoso.com' },
  { name: 'Anna Wu', email: 'anna.wu@contoso.com' },
  { name: '', email: 'ann.x@contoso.com' },
];

// The provider the audience rule picks. By default OneDrive, like the server
// for an all-email audience; a test may return another kind from opts.get.
const PROVIDER_OD = {
  kind: 'onedrive',
  reason: 'You are not signed in to GitHub.',
  notice: null,
  label: 'OneDrive',
  invitation_notice: null,
};
const PROVIDER_GH = {
  kind: 'github',
  reason: 'You are signed in to GitHub.',
  notice: null,
  label: 'GitHub',
  invitation_notice:
    'GitHub will email an invitation to each person you add. AI Gator does not send these emails.',
};
const GIT_OK = {
  available: true,
  version: 'git version 2.52.0',
  install: { url: 'https://git-scm.com/download/win', label: 'Git for Windows' },
};
const GIT_MISSING = {
  available: false,
  version: '',
  install: { url: 'https://git-scm.com/download/win', label: 'Git for Windows' },
};

// does a provider URL ask for this provider kind, by its prefer parameter or by scope?
function providerAnswer(url) {
  if (url.indexOf('prefer=github') !== -1) return PROVIDER_GH;
  return PROVIDER_OD;
}

function defaultGet(url) {
  if (url.startsWith('/api/skills/share/locations')) return json(clone(LOCATIONS));
  if (url.startsWith('/api/skills/share/check')) return json(checkBody(PRIVATE));
  if (url.startsWith('/api/skills/share/provider')) return json(clone(providerAnswer(url)));
  if (url.startsWith('/api/skills/share/preview')) {
    const kind = /[?&]provider=([a-z]+)/.exec(url);
    const message =
      kind && kind[1] === 'github'
        ? 'Open it here: (link added when you send)\nIf the link does not open, the skill is in GitHub: (link added when you send)'
        : PREVIEW.message;
    return json({ title: PREVIEW.title, message: message });
  }
  if (url.startsWith('/api/skills/share/inventory')) return json(clone(INVENTORY));
  if (url.startsWith('/api/skills/share/git')) return json(clone(GIT_OK));
  return fail(404, 'not_found', 'No route ' + url);
}

// opts.get / opts.post answer first; returning undefined falls through to the
// defaults above. Payloads are copied to plain objects because values made
// inside the vm context do not deepStrictEqual outer literals.
function makeEnv(opts) {
  const calls = {
    get: [],
    post: [],
    order: [],
    alerts: [],
    toasts: [],
    cards: [],
    downloads: [],
    refresh: 0,
  };
  const deps = {
    getJson: async (url) => {
      calls.get.push(url);
      const own = opts.get ? await opts.get(url) : undefined;
      return own != null ? own : defaultGet(url);
    },
    postJson: async (url, payload) => {
      calls.post.push({ url, payload: clone(payload) });
      calls.order.push(url.split('/').pop());
      const own = opts.post ? await opts.post(url, clone(payload)) : undefined;
      if (own != null) return own;
      if (url === '/api/skills/share/publish') return json(clone(PUBLISHED));
      if (url === '/api/skills/share/draft') return json(clone(DRAFT));
      return fail(404, 'not_found', 'No route ' + url);
    },
    downloadSkill: (id) => {
      calls.downloads.push(id);
    },
    showAlert: (message, kind) => {
      calls.alerts.push([message, kind]);
    },
    showToast: (message, type) => {
      calls.order.push('toast');
      calls.toasts.push([message, type]);
    },
    showDraftCard: (type, data) => {
      calls.order.push('card');
      calls.cards.push({ type, data: clone(data) });
    },
    // The draft card lands in the chat, but Share is opened from the Settings
    // drawer, so the flow must close the drawer to reveal it.
    closeDrawer: () => {
      calls.order.push('drawer');
    },
    refresh: () => {
      calls.refresh += 1;
    },
  };
  if (opts.search) deps.searchPeople = opts.search;
  return { calls, deps };
}

function boot(opts) {
  opts = opts || {};
  const dom = makeDom();
  const clock = makeClock();
  const env = makeEnv(opts);
  const clip = { written: [] };
  let navigator;
  if (!opts.noClipboard) {
    navigator = {
      clipboard: {
        writeText: async (text) => {
          if (opts.clipboardFails) throw new Error('denied');
          env.calls.order.push('copy');
          clip.written.push(text);
        },
      },
    };
  }
  const api = load(dom, {
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    AbortController,
    navigator,
  });
  const t = { dom, clock, env, calls: env.calls, clip, api };

  t.start = () => {
    t.shell = api.openShareModal(opts.skill || SKILL, env.deps);
    return t;
  };
  t.root = () => dom.document.body.children[0] || null;
  t.text = () => (t.root() ? t.root().textContent : '');
  t.cls = (name) => dom.allByClass(t.root(), name);
  t.one = (name) => dom.byClass(t.root(), name);
  t.heading = () => t.one('mp-modal-title').textContent;
  t.btn = (label) => dom.find(t.root(), (el) => el.tag === 'button' && el.textContent === label);
  t.press = async (label) => {
    const b = t.btn(label);
    assert(b, 'no button "' + label + '" in: ' + t.text());
    b.click();
    await flush();
  };
  t.radios = () => dom.findAll(t.root(), (el) => el.tag === 'input' && el.type === 'radio');
  t.checkbox = () => dom.find(t.root(), (el) => el.tag === 'input' && el.type === 'checkbox');
  t.nextDisabled = () => t.btn('Next').disabled;
  t.status = () => t.one('ss-status-host').textContent;
  return t;
}

async function open(opts) {
  const t = boot(opts).start();
  await flush();
  return t;
}

function rowLabels(t) {
  return t.cls('ss-loc-name').map((n) => {
    const tag = t.dom.byClass(n, 'ss-tag');
    return [n.firstChild.textContent, tag ? tag.textContent : ''];
  });
}
const selectedRow = (t) => t.cls('ss-loc').findIndex((r) => t.dom.hasClass(r, 'is-selected'));

async function pickRadio(t, i) {
  const r = t.radios()[i];
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
}

// ── Step 1: where to save ─────────────────────────────────────────────────

test('opens on Save with a loading line and asks for the locations of this skill', async () => {
  const t = boot().start();
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
  assert(t.text().includes('Loading your folders...'));
  assert.deepStrictEqual(
    t.cls('ss-step').map((b) => b.textContent),
    ['1Save', '2Share'],
  );
  assert.strictEqual(t.dom.byClass(t.root(), 'is-current').getAttribute('aria-current'), 'step');
  await flush();
  assert.strictEqual(t.calls.get[0], '/api/skills/share/locations?skill_id=weekly-report');
  assert(!t.text().includes('Loading your folders...'));
});

test('lists the default folder first and selected, then recent ones, as radios', async () => {
  const t = await open();
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Save to');
  assert.deepStrictEqual(rowLabels(t), [
    ['OneDrive › AI Gator Skills', 'Default'],
    ['Contoso Team › Documents › Team Skills', 'Recent'],
  ]);
  assert.strictEqual(t.radios().length, 2);
  assert.strictEqual(selectedRow(t), 0);
  assert.strictEqual(t.radios()[0].checked, true);
  assert(t.btn('Choose another folder...'));
});

test('checks the default folder on open without a drive or folder id', async () => {
  const t = await open();
  assert.deepStrictEqual(t.calls.get.slice(1), ['/api/skills/share/check?skill_id=weekly-report']);
});

test('a private folder says so and enables Next without any acknowledgement', async () => {
  const t = await open();
  assert(t.status().includes('Only you can see this folder'));
  assert.strictEqual(t.checkbox(), null);
  assert.strictEqual(t.nextDisabled(), false);
});

test('choosing a recent folder checks it with its drive and folder ids', async () => {
  const t = await open();
  await pickRadio(t, 1);
  assert.strictEqual(selectedRow(t), 1);
  assert.strictEqual(
    t.calls.get[2],
    '/api/skills/share/check?skill_id=weekly-report&drive_id=b!team&folder_id=f1',
  );
});

test('while a folder is being checked Next is off and a checking line shows', async () => {
  const gates = [];
  const t = await open({
    get: (url) => {
      if (url.includes('/share/check')) {
        const d = defer();
        gates.push(d);
        return d.promise;
      }
    },
  });
  assert(t.status().includes('Checking who can see this folder...'));
  assert.strictEqual(t.nextDisabled(), true);
  gates[0].resolve(json(checkBody(PRIVATE)));
  await flush();
  assert.strictEqual(t.nextDisabled(), false);
  assert(!t.status().includes('Checking'));
});

test('a library folder needs the acknowledgement before Next', async () => {
  const t = await open({
    get: (url) => (url.includes('/share/check') ? json(checkBody(LIBRARY)) : undefined),
  });
  assert(t.status().includes('Everyone in Contoso Team (about 1,200 people) can see it'));
  assert(t.status().includes('Anyone in this library can open this skill without being added.'));
  assert(t.status().includes('I understand everyone with access to Contoso Team can see it'));
  assert.strictEqual(t.nextDisabled(), true);
  const box = t.checkbox();
  box.checked = true;
  t.dom.fire(box, 'change');
  assert.strictEqual(t.nextDisabled(), false);
  box.checked = false;
  t.dom.fire(box, 'change');
  assert.strictEqual(t.nextDisabled(), true);
});

test('a library without a head count still names the library', async () => {
  const audience = { kind: 'library', name: 'Contoso Team' };
  const t = await open({
    get: (url) => (url.includes('/share/check') ? json(checkBody(audience)) : undefined),
  });
  assert(t.status().includes('Everyone with access to Contoso Team can see it'));
});

test('an organization-wide folder needs the acknowledgement and is flagged as broad', async () => {
  const t = await open({
    get: (url) => (url.includes('/share/check') ? json(checkBody({ kind: 'org' })) : undefined),
  });
  assert(t.status().includes('Everyone in your organization can see it'));
  assert(t.status().includes('I understand everyone in my organization can see it'));
  assert(t.dom.byClass(t.root(), 'ss-audience').className.includes('is-broad'));
  assert.strictEqual(t.nextDisabled(), true);
  const box = t.checkbox();
  box.checked = true;
  t.dom.fire(box, 'change');
  assert.strictEqual(t.nextDisabled(), false);
});

test('an already shared folder needs the acknowledgement, with or without a count', async () => {
  let audience = { kind: 'folder', approx_count: 12 };
  const t = await open({
    get: (url) => (url.includes('/share/check') ? json(checkBody(audience)) : undefined),
  });
  assert(t.status().includes('Already shared with 12 people'));
  assert(t.status().includes('I understand they can see it'));
  assert.strictEqual(t.nextDisabled(), true);
  audience = { kind: 'folder' };
  const u = await open({
    get: (url) => (url.includes('/share/check') ? json(checkBody(audience)) : undefined),
  });
  assert(u.status().includes('Already shared with other people'));
});

test('changing the folder clears the acknowledgement', async () => {
  const t = await open({
    get: (url) => {
      if (!url.includes('/share/check')) return undefined;
      return json(checkBody(url.includes('drive_id') ? PRIVATE : LIBRARY));
    },
  });
  const box = t.checkbox();
  box.checked = true;
  t.dom.fire(box, 'change');
  assert.strictEqual(t.nextDisabled(), false);
  await pickRadio(t, 1);
  assert.strictEqual(t.nextDisabled(), false, 'private recent folder needs no acknowledgement');
  await pickRadio(t, 0);
  assert.strictEqual(t.checkbox().checked, false);
  assert.strictEqual(t.nextDisabled(), true);
});

test('Next does nothing while the acknowledgement is missing', async () => {
  const t = await open({
    get: (url) => (url.includes('/share/check') ? json(checkBody(LIBRARY)) : undefined),
  });
  await t.press('Next');
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Save to');
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
});

test('a skill with this name from someone else blocks the folder', async () => {
  const existing = { title: 'Weekly report', version: 3, author: 'Dana Kim', yours: false };
  const t = await open({
    get: (url) =>
      url.includes('/share/check') ? json(checkBody(PRIVATE, { existing })) : undefined,
  });
  assert(t.status().includes('A skill with this name is already there'));
  assert(t.status().includes('"weekly-report" in this folder was created by Dana Kim'));
  assert.strictEqual(t.nextDisabled(), true);
  assert.strictEqual(t.dom.byClass(t.root(), 'ss-audience').getAttribute('role'), 'alert');
});

test('a taken folder without an author says someone else, and my own copy is fine', async () => {
  let existing = { yours: false };
  const t = await open({
    get: (url) =>
      url.includes('/share/check') ? json(checkBody(PRIVATE, { existing })) : undefined,
  });
  assert(t.status().includes('created by someone else'));
  existing = { title: 'Weekly report', version: 3, author: 'Me', yours: true };
  const u = await open({
    get: (url) =>
      url.includes('/share/check') ? json(checkBody(PRIVATE, { existing })) : undefined,
  });
  assert(u.status().includes('Only you can see this folder'));
  assert.strictEqual(u.nextDisabled(), false);
});

test('a folder that is gone blocks Next', async () => {
  const t = await open({
    get: (url) =>
      url.includes('/share/check')
        ? json(checkBody(PRIVATE, { ok: false, reason: 'not_found' }))
        : undefined,
  });
  assert(t.status().includes('This folder is no longer available'));
  assert(t.status().includes('Choose another folder.'));
  assert.strictEqual(t.nextDisabled(), true);
});

test('a failed check shows the server message and Try again re-runs it', async () => {
  let n = 0;
  const t = await open({
    get: (url) => {
      if (!url.includes('/share/check')) return undefined;
      n += 1;
      return n === 1 ? fail(502, 'graph_down', 'OneDrive is not answering.') : undefined;
    },
  });
  assert(t.status().includes('Could not check this folder'));
  assert(t.status().includes('OneDrive is not answering.'));
  assert.strictEqual(t.nextDisabled(), true);
  await t.press('Try again');
  assert.strictEqual(n, 2);
  assert(t.status().includes('Only you can see this folder'));
  assert.strictEqual(t.nextDisabled(), false);
});

test('a check that never reaches the server uses the generic message', async () => {
  const t = await open({
    get: (url) => {
      if (url.includes('/share/check')) throw new Error('offline');
    },
  });
  assert(t.status().includes('Could not check this folder. Try again.'));
  assert.strictEqual(t.nextDisabled(), true);
});

test('a slow check for a folder I already left is ignored', async () => {
  const gates = [];
  const t = await open({
    get: (url) => {
      if (url.includes('/share/check')) {
        const d = defer();
        gates.push(d);
        return d.promise;
      }
    },
  });
  await pickRadio(t, 1);
  assert.strictEqual(gates.length, 2);
  gates[1].resolve(json(checkBody(PRIVATE)));
  await flush();
  gates[0].resolve(json(checkBody(LIBRARY)));
  await flush();
  assert(t.status().includes('Only you can see this folder'));
  assert(!t.status().includes('Everyone'));
  assert.strictEqual(t.nextDisabled(), false);
});

test('the path the check reports replaces the label of the folder that was checked', async () => {
  const location = { path: ['Contoso Team', 'Documents', 'Team Skills (renamed)'] };
  const t = await open({
    get: (url) => (url.includes('drive_id') ? json(checkBody(PRIVATE, { location })) : undefined),
  });
  await pickRadio(t, 1);
  assert.deepStrictEqual(rowLabels(t), [
    ['OneDrive › AI Gator Skills', 'Default'],
    ['Contoso Team › Documents › Team Skills (renamed)', 'Recent'],
  ]);
});

test('Next moves to Share and the finished Save step becomes a way back', async () => {
  const t = await open();
  await t.press('Next');
  assert.deepStrictEqual(
    t.cls('ss-step').map((b) => b.textContent),
    ['Save', '2Share'],
  );
  assert.strictEqual(t.cls('ss-step')[0].getAttribute('data-done'), 'true');
  assert.strictEqual(t.cls('ss-step')[1].getAttribute('data-done'), 'false');
  assert(t.btn('Back'));
  await t.dom.byClass(t.root(), 'is-done').click();
  await flush();
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Save to');
});

// ── Folders could not be loaded ───────────────────────────────────────────

test('when the folders fail to load the server text shows with Try again and a download', async () => {
  const t = await open({
    get: (url) =>
      url.startsWith('/api/skills/share/locations')
        ? fail(503, 'unavailable', 'OneDrive is not connected.')
        : undefined,
  });
  const alert = t.dom.find(t.root(), (el) => el.tag === 'p' && el.getAttribute('role') === 'alert');
  assert.strictEqual(alert.textContent, 'OneDrive is not connected.');
  assert(t.btn('Try again'));
  assert(t.btn('Download file instead'));
  assert.strictEqual(t.radios().length, 0);
});

test('a locations answer without a default folder is a load failure', async () => {
  const t = await open({
    get: (url) => (url.startsWith('/api/skills/share/locations') ? json({}) : undefined),
  });
  assert(t.text().includes('Could not load your folders. Try again.'));
});

test('a locations request that throws uses the generic load message', async () => {
  const t = await open({
    get: (url) => {
      if (url.startsWith('/api/skills/share/locations')) throw new Error('offline');
    },
  });
  assert(t.text().includes('Could not load your folders. Try again.'));
});

test('Try again reloads the folders and then shows them', async () => {
  let n = 0;
  const t = await open({
    get: (url) => {
      if (!url.startsWith('/api/skills/share/locations')) return undefined;
      n += 1;
      return n === 1 ? fail(500, 'boom', 'Could not load your folders. Try again.') : undefined;
    },
  });
  await t.press('Try again');
  assert.strictEqual(n, 2);
  assert.strictEqual(t.radios().length, 2);
  assert(!t.text().includes('Download file instead'));
});

test('Download file instead closes the modal and downloads the skill', async () => {
  const t = await open({
    get: (url) =>
      url.startsWith('/api/skills/share/locations') ? fail(500, 'boom', 'Nope') : undefined,
  });
  await t.press('Download file instead');
  assert.strictEqual(t.root(), null);
  assert.deepStrictEqual(t.calls.downloads, ['weekly-report']);
});

// ── A skill that already has a folder ─────────────────────────────────────

const CURRENT = {
  drive_id: 'b!team',
  folder_id: 'f7',
  name: 'weekly-report',
  path: ['Contoso Team', 'Documents', 'Team Skills'],
  web_url: '',
};
const lockedLocations = (url) =>
  url.startsWith('/api/skills/share/locations')
    ? json({ default: LOC_DEFAULT, recent: [LOC_RECENT], current: CURRENT })
    : undefined;

test('a skill saved before is locked to its folder: no radios, and a private folder needs no acknowledgement', async () => {
  const t = await open({
    get: (url) => {
      if (url.includes('/share/check')) return json(checkBody(PRIVATE));
      return lockedLocations(url);
    },
  });
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Saved in');
  assert.strictEqual(t.radios().length, 0);
  assert.deepStrictEqual(
    t.cls('ss-loc-name').map((n) => n.textContent),
    ['Contoso Team › Documents › Team Skills'],
  );
  assert(t.text().includes('This skill is already saved here. Updates go to the same folder.'));
  assert.strictEqual(t.btn('Choose another folder...'), null);
  assert.deepStrictEqual(t.calls.get, [
    '/api/skills/share/locations?skill_id=weekly-report',
    '/api/skills/share/check?skill_id=weekly-report&drive_id=b!team&folder_id=f7',
  ]);
  assert(t.text().includes('Only you can see this folder'));
  assert.strictEqual(t.nextDisabled(), false);
});

// The folder is fixed once a skill is saved, but its audience rule is the same
// as on a new save: if other people can already open it, the server wants the
// sender to acknowledge that first. Missing this on the Saved-in view is what
// used to hand the sender "Could not save to this folder" at the end.
test('a saved skill whose folder others can open asks for the acknowledgement before Next', async () => {
  const t = await open({
    get: (url) => {
      if (url.includes('/share/check')) return json(checkBody(LIBRARY));
      return lockedLocations(url);
    },
  });
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Saved in');
  assert(t.status().includes('Everyone in Contoso Team'));
  assert(t.status().includes('I understand everyone with access to Contoso Team can see it'));
  assert.strictEqual(t.nextDisabled(), true);
  const box = t.checkbox();
  box.checked = true;
  t.dom.fire(box, 'change');
  assert.strictEqual(t.nextDisabled(), false);
});

test('a Saved-in folder whose check fails shows the error and keeps Next off until it resolves', async () => {
  let answer = 'fail';
  const t = await open({
    get: (url) => {
      if (!url.includes('/share/check')) return lockedLocations(url);
      return answer === 'fail'
        ? fail(500, 'boom', 'The check did not answer.')
        : json(checkBody(PRIVATE));
    },
  });
  assert(t.text().includes('Could not check this folder'));
  assert(t.text().includes('The check did not answer.'));
  assert.strictEqual(t.nextDisabled(), true);
  answer = 'ok';
  t.dom.fire(t.btn('Try again'), 'click');
  await flush();
  assert.strictEqual(
    t.nextDisabled(),
    false,
    'a private folder needs no tick once the check passes',
  );
});

test('a locked skill opens Share with nobody added, and sending waits for a person', async () => {
  const t = await open({ get: lockedLocations });
  await t.press('Next');
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Share with');
  assert.strictEqual(t.btn('Share and review email').disabled, true);
  assert.deepStrictEqual(t.calls.post, []);
});

// ── Folder chooser ────────────────────────────────────────────────────────

const SITES = {
  sites: [
    { id: 'site,1', name: 'Contoso Team' },
    { id: 'site2', name: 'Design' },
  ],
};
const folder = (id, name, extra) =>
  Object.assign({ id, name, is_folder: true, has_children: false, web_url: '' }, extra);

// Answers the OneDrive listing routes the chooser calls. `extra` replaces or
// adds routes; a route may be a function of the url.
function chooserRoutes(extra) {
  const table = Object.assign(
    {
      '/api/onedrive/sites': json(SITES),
      '/api/onedrive/folders?parent=root': json({
        items: [
          folder('d1', 'Projects', { drive_id: 'b!me', has_children: true }),
          folder('d2', 'Notes', { drive_id: 'b!me' }),
          { id: 'x', name: 'a.txt', is_folder: false },
        ],
      }),
      '/api/onedrive/folders?parent=d1': json({ items: [] }),
      '/api/onedrive/sites/site%2C1/drives': json({
        drives: [{ id: 'b!team', name: 'Documents' }],
      }),
      '/api/onedrive/drives/b!team/folders?parent=root': json({
        items: [
          folder('f1', 'Team Skills', {
            has_children: true,
            web_url: 'https://contoso.sharepoint.com/sites/team',
          }),
          folder('f9', 'Archive'),
        ],
      }),
      '/api/onedrive/drives/b!team/folders?parent=f1': json({ items: [] }),
    },
    extra,
  );
  return (url) => {
    const r = table[url];
    return typeof r === 'function' ? r(url) : r;
  };
}

async function inChooser(routes, opts) {
  const t = await open(Object.assign({ get: chooserRoutes(routes) }, opts));
  await t.press('Choose another folder...');
  return t;
}
async function goTo(t, names) {
  for (const n of names) await t.press(n);
}
const foldRows = (t) => t.cls('ss-fold').map((b) => b.textContent);
const crumbs = (t) => t.cls('ss-crumb').map((b) => b.textContent);
const nameInput = (t) =>
  t.dom.find(
    t.root(),
    (el) => el.tag === 'input' && el.getAttribute('aria-label') === 'New folder name',
  );
function typeName(t, text) {
  const i = nameInput(t);
  i.value = text;
  t.dom.fire(i, 'input');
}
const newFolderError = (t) => t.dom.byClass(t.root(), 'ss-newrow-error').textContent;

test('the chooser starts at My OneDrive and the SharePoint sites', async () => {
  const t = await inChooser();
  assert.strictEqual(t.heading(), 'Choose a folder');
  assert.deepStrictEqual(foldRows(t), ['My OneDrive', 'Contoso Team', 'Design']);
  assert.deepStrictEqual(
    t.cls('ss-group').map((g) => g.textContent),
    ['Your OneDrive', 'SharePoint sites'],
  );
  assert.deepStrictEqual(crumbs(t), ['Folders']);
  assert.deepStrictEqual(
    t.cls('ss-step').map((b) => b.textContent),
    ['1Save', '2Share'],
  );
  assert.strictEqual(t.btn('Select this folder').disabled, true);
  assert.strictEqual(t.btn('New folder'), null);
  assert(t.calls.get.includes('/api/onedrive/sites'));
});

test('Back leaves the chooser with the folder choice unchanged', async () => {
  const t = await inChooser();
  await t.press('Back');
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
  assert.strictEqual(t.radios().length, 2);
  assert.strictEqual(selectedRow(t), 0);
});

test('a failed sites call keeps My OneDrive and shows a note', async () => {
  const t = await inChooser({ '/api/onedrive/sites': fail(403, 'forbidden', 'No sites for you') });
  assert.deepStrictEqual(foldRows(t), ['My OneDrive']);
  assert.deepStrictEqual(
    t.cls('ss-empty').map((n) => n.textContent),
    ['Could not load SharePoint sites.'],
  );
});

test('My OneDrive lists only folders and each level adds a crumb', async () => {
  const t = await inChooser();
  await t.press('My OneDrive');
  assert.deepStrictEqual(foldRows(t), ['Projects', 'Notes']);
  assert.deepStrictEqual(crumbs(t), ['Folders', 'My OneDrive']);
  assert.strictEqual(t.btn('Select this folder').disabled, true);
  await t.press('Projects');
  assert(t.calls.get.includes('/api/onedrive/folders?parent=d1'));
  assert.deepStrictEqual(crumbs(t), ['Folders', 'My OneDrive', 'Projects']);
  assert.deepStrictEqual(
    t.cls('ss-empty').map((n) => n.textContent),
    ['No folders here'],
  );
  assert.strictEqual(t.btn('Select this folder').disabled, false);
});

test('a crumb goes back up and drops the levels below it', async () => {
  const t = await inChooser();
  await goTo(t, ['My OneDrive', 'Projects', 'My OneDrive']);
  assert.deepStrictEqual(crumbs(t), ['Folders', 'My OneDrive']);
  assert.deepStrictEqual(foldRows(t), ['Projects', 'Notes']);
  await t.press('Folders');
  assert.deepStrictEqual(crumbs(t), ['Folders']);
  assert.deepStrictEqual(foldRows(t), ['My OneDrive', 'Contoso Team', 'Design']);
});

test('a site opens its libraries and a library opens its folders; Select waits for a folder', async () => {
  const t = await inChooser();
  await t.press('Contoso Team');
  assert(t.calls.get.includes('/api/onedrive/sites/site%2C1/drives'));
  assert.deepStrictEqual(foldRows(t), ['Documents']);
  assert.strictEqual(t.btn('Select this folder').disabled, true);
  await t.press('Documents');
  assert(t.calls.get.includes('/api/onedrive/drives/b!team/folders?parent=root'));
  assert.deepStrictEqual(foldRows(t), ['Team Skills', 'Archive']);
  assert.strictEqual(t.btn('Select this folder').disabled, true);
  await t.press('Archive');
  assert(t.calls.get.includes('/api/onedrive/drives/b!team/folders?parent=f9'));
  assert.strictEqual(t.btn('Select this folder').disabled, false);
});

test('Select adds the folder as Chosen after the default, selects it and checks it', async () => {
  const t = await inChooser();
  await goTo(t, ['Contoso Team', 'Documents', 'Archive', 'Select this folder']);
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
  assert.deepStrictEqual(rowLabels(t), [
    ['OneDrive › AI Gator Skills', 'Default'],
    ['Contoso Team › Documents › Archive', 'Chosen'],
    ['Contoso Team › Documents › Team Skills', 'Recent'],
  ]);
  assert.strictEqual(selectedRow(t), 1);
  assert.strictEqual(
    t.calls.get[t.calls.get.length - 1],
    '/api/skills/share/check?skill_id=weekly-report&drive_id=b!team&folder_id=f9',
  );
  assert(t.status().includes('Only you can see this folder'));
  assert.strictEqual(t.nextDisabled(), false);
});

test('choosing a folder that is already listed selects that row instead of adding one', async () => {
  const t = await inChooser();
  await goTo(t, ['Contoso Team', 'Documents', 'Team Skills', 'Select this folder']);
  assert.strictEqual(t.radios().length, 2);
  assert.strictEqual(selectedRow(t), 1);
  assert.strictEqual(rowLabels(t)[1][1], 'Recent');
});

test('a second chosen folder replaces the first one', async () => {
  const t = await inChooser();
  await goTo(t, ['Contoso Team', 'Documents', 'Archive', 'Select this folder']);
  await t.press('Choose another folder...');
  await goTo(t, ['My OneDrive', 'Projects', 'Select this folder']);
  assert.deepStrictEqual(rowLabels(t), [
    ['OneDrive › AI Gator Skills', 'Default'],
    ['My OneDrive › Projects', 'Chosen'],
    ['Contoso Team › Documents › Team Skills', 'Recent'],
  ]);
  assert.strictEqual(selectedRow(t), 1);
  assert.strictEqual(
    t.calls.get[t.calls.get.length - 1],
    '/api/skills/share/check?skill_id=weekly-report&drive_id=b!me&folder_id=d1',
  );
});

test('a chosen folder that needs the acknowledgement keeps Next off until it is ticked', async () => {
  const t = await inChooser(
    {},
    {
      get: (url) =>
        url.includes('folder_id=f9') ? json(checkBody({ kind: 'org' })) : chooserRoutes()(url),
    },
  );
  await goTo(t, ['Contoso Team', 'Documents', 'Archive', 'Select this folder']);
  assert.strictEqual(t.nextDisabled(), true);
  assert(t.status().includes('Everyone in your organization can see it'));
});

// ── New folder ────────────────────────────────────────────────────────────

function createRoutes() {
  const state = { created: false };
  return {
    state,
    get: {
      '/api/onedrive/drives/b!team/folders?parent=f1': () =>
        json({ items: state.created ? [folder('f2', 'Shared')] : [] }),
      '/api/onedrive/drives/b!team/folders?parent=f2': json({ items: [] }),
    },
    post: (url) => {
      if (url === '/api/onedrive/drives/b!team/folders/f1') {
        state.created = true;
        return json({ id: 'f2', name: 'Shared' }, 201);
      }
    },
  };
}

test('New folder posts the name with conflict fail and steps into the new folder', async () => {
  const c = createRoutes();
  const t = await inChooser(c.get, { post: c.post });
  await goTo(t, ['Contoso Team', 'Documents', 'Team Skills', 'New folder']);
  assert(nameInput(t));
  assert.strictEqual(t.btn('Create').disabled, true);
  typeName(t, '  Shared ');
  assert.strictEqual(t.btn('Create').disabled, false);
  await t.press('Create');
  assert.deepStrictEqual(t.calls.post, [
    {
      url: '/api/onedrive/drives/b!team/folders/f1',
      payload: { name: 'Shared', conflict: 'fail' },
    },
  ]);
  assert.deepStrictEqual(crumbs(t), [
    'Folders',
    'Contoso Team',
    'Documents',
    'Team Skills',
    'Shared',
  ]);
  assert.strictEqual(nameInput(t), null);
  assert.strictEqual(t.btn('Select this folder').disabled, false);
});

test('Enter in the name box creates the folder', async () => {
  const c = createRoutes();
  const t = await inChooser(c.get, { post: c.post });
  await goTo(t, ['Contoso Team', 'Documents', 'Team Skills', 'New folder']);
  typeName(t, 'Shared');
  const e = t.dom.fire(nameInput(t), 'keydown', { key: 'Enter' });
  await flush();
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(t.calls.post.length, 1);
});

test('the create route follows where the new folder goes', async () => {
  const cases = [
    [['My OneDrive'], '/api/onedrive/folders/root'],
    [['My OneDrive', 'Projects'], '/api/onedrive/folders/d1'],
    [['Contoso Team', 'Documents'], '/api/onedrive/drives/b!team/folders/root'],
    [['Contoso Team', 'Documents', 'Archive'], '/api/onedrive/drives/b!team/folders/f9'],
  ];
  for (const [path, url] of cases) {
    const t = await inChooser();
    await goTo(t, path.concat('New folder'));
    typeName(t, 'Fresh');
    await t.press('Create');
    assert.strictEqual(t.calls.post[0].url, url, path.join(' > '));
  }
});

test('a SharePoint site is not a place to create a folder', async () => {
  const t = await inChooser();
  await t.press('Contoso Team');
  assert.strictEqual(t.btn('New folder'), null);
});

test('Create stays off for an empty name and Cancel posts nothing', async () => {
  const t = await inChooser();
  await goTo(t, ['My OneDrive', 'New folder']);
  assert.strictEqual(t.btn('Create').disabled, true);
  typeName(t, '   ');
  assert.strictEqual(t.btn('Create').disabled, true);
  await t.press('Cancel');
  assert.strictEqual(nameInput(t), null);
  assert.strictEqual(t.calls.post.length, 0);
});

test('a name that matches a folder already listed is refused before any request', async () => {
  const t = await inChooser();
  await goTo(t, ['Contoso Team', 'Documents', 'New folder']);
  typeName(t, 'archive');
  assert.strictEqual(newFolderError(t), 'A folder with that name already exists');
  assert.strictEqual(nameInput(t).getAttribute('aria-invalid'), 'true');
  assert.strictEqual(t.btn('Create').disabled, true);
  const e = t.dom.fire(nameInput(t), 'keydown', { key: 'Enter' });
  await flush();
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(t.calls.post.length, 0);
  typeName(t, 'Archive 2');
  assert.strictEqual(newFolderError(t), '');
  assert.strictEqual(t.btn('Create').disabled, false);
});

test('a folder_exists answer shows the same sentence and keeps the box open', async () => {
  const t = await inChooser({}, { post: () => fail(409, 'folder_exists', 'nameAlreadyExists') });
  await goTo(t, ['My OneDrive', 'New folder']);
  typeName(t, 'Race');
  await t.press('Create');
  assert.strictEqual(t.calls.post.length, 1);
  assert.strictEqual(newFolderError(t), 'A folder with that name already exists');
  assert(nameInput(t));
  assert.strictEqual(nameInput(t).value, 'Race');
  typeName(t, 'Race 2');
  assert.strictEqual(newFolderError(t), '');
});

test('other create failures show the server text, or a generic one when nothing came back', async () => {
  const t = await inChooser({}, { post: () => fail(500, 'graph_error', 'OneDrive is busy.') });
  await goTo(t, ['My OneDrive', 'New folder']);
  typeName(t, 'Fresh');
  await t.press('Create');
  assert.strictEqual(newFolderError(t), 'OneDrive is busy.');
  const u = await inChooser(
    {},
    {
      post: () => {
        throw new Error('offline');
      },
    },
  );
  await goTo(u, ['My OneDrive', 'New folder']);
  typeName(u, 'Fresh');
  await u.press('Create');
  assert.strictEqual(newFolderError(u), 'Could not create the folder. Try again.');
});

// ── Listing problems and the Escape key ───────────────────────────────────

test('a failed folder list shows the error with Try again', async () => {
  let n = 0;
  const t = await inChooser({
    '/api/onedrive/drives/b!team/folders?parent=root': () => {
      n += 1;
      return n === 1
        ? fail(500, 'graph_error', 'Could not load your folders. Try again.')
        : json({ items: [folder('f9', 'Archive')] });
    },
  });
  await goTo(t, ['Contoso Team', 'Documents']);
  const bad = t.dom.find(t.root(), (el) => el.getAttribute && el.getAttribute('role') === 'alert');
  assert(bad.textContent.includes('Could not load your folders. Try again.'));
  assert.strictEqual(t.btn('Select this folder').disabled, true);
  await t.press('Try again');
  assert.strictEqual(n, 2);
  assert.deepStrictEqual(foldRows(t), ['Archive']);
});

test('while a list is loading nothing can be selected or created', async () => {
  const gate = defer();
  const t = await inChooser({ '/api/onedrive/folders?parent=d1': () => gate.promise });
  await goTo(t, ['My OneDrive', 'Projects']);
  assert(t.text().includes('Loading...'));
  assert.strictEqual(t.btn('Select this folder').disabled, true);
  assert.strictEqual(t.btn('New folder'), null);
  gate.resolve(json({ items: [folder('d3', 'Deep')] }));
  await flush();
  assert.deepStrictEqual(foldRows(t), ['Deep']);
  assert.strictEqual(t.btn('Select this folder').disabled, false);
});

test('a list that arrives after I moved up is ignored', async () => {
  const gate = defer();
  const t = await inChooser({ '/api/onedrive/folders?parent=root': () => gate.promise });
  await t.press('My OneDrive');
  await t.press('Folders');
  assert.deepStrictEqual(crumbs(t), ['Folders']);
  gate.resolve(json({ items: [folder('d1', 'Late')] }));
  await flush();
  assert.deepStrictEqual(foldRows(t), ['My OneDrive', 'Contoso Team', 'Design']);
  assert.deepStrictEqual(crumbs(t), ['Folders']);
});

test('Escape leaves the New folder box, then the chooser, then the modal', async () => {
  const t = await inChooser();
  await goTo(t, ['My OneDrive', 'New folder']);
  assert(nameInput(t));
  let e = t.dom.key('Escape');
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(nameInput(t), null);
  assert.strictEqual(t.heading(), 'Choose a folder');
  t.dom.key('Escape');
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
  assert(t.root());
  t.dom.key('Escape');
  assert.strictEqual(t.root(), null);
});

// ── Step 2: the people field ──────────────────────────────────────────────

function makeSearch(handler) {
  const calls = [];
  const fn = (q, signal) => {
    calls.push({ q, signal });
    return handler ? handler(q, signal, calls.length) : Promise.resolve(clone(PEOPLE));
  };
  fn.calls = calls;
  return fn;
}

// Every call waits until the test resolves it, in call order.
function gatedSearch() {
  const pending = [];
  const fn = makeSearch(() => {
    const d = defer();
    pending.push(d);
    return d.promise;
  });
  fn.pending = pending;
  return fn;
}

async function toShare(opts) {
  const t = await open(opts);
  await t.press('Next');
  return t;
}
const inputOf = (t) =>
  t.dom.find(
    t.root(),
    (el) => el.tag === 'input' && el.getAttribute('aria-label') === 'People to share with',
  );
function typeInto(t, text) {
  const i = inputOf(t);
  i.value = text;
  t.dom.fire(i, 'input');
  return i;
}
function enter(t, text) {
  const i = inputOf(t);
  i.value = text;
  return t.dom.fire(i, 'keydown', { key: 'Enter' });
}
const key = (t, k) => t.dom.fire(inputOf(t), 'keydown', { key: k });
const chipNames = (t) => t.cls('ss-chip').map((c) => c.firstChild.textContent);
const suggestRows = (t) =>
  t.cls('ss-suggest-item').map((li) => li.children.map((c) => c.textContent));
const listHidden = (t) => t.one('ss-suggest').hidden;
const fieldError = (t) => t.one('ss-error').textContent;
const noticeTitles = (t) => t.cls('ss-notice-title').map((n) => n.textContent);
async function search(t, q) {
  typeInto(t, q);
  t.clock.tick(250);
  await flush();
}
const ANN = [
  ['Ann Lee', 'Ann.Lee@contoso.com'],
  ['Anna Wu', 'anna.wu@contoso.com'],
  ['ann.x@contoso.com'],
];

test('nothing is searched until two characters are typed', async () => {
  const s = makeSearch();
  const t = await toShare({ search: s });
  typeInto(t, 'a');
  t.clock.tick(1000);
  await flush();
  assert.strictEqual(s.calls.length, 0);
  assert.strictEqual(listHidden(t), true);
  typeInto(t, 'an');
  t.clock.tick(249);
  assert.strictEqual(s.calls.length, 0);
  t.clock.tick(1);
  await flush();
  assert.deepStrictEqual(
    s.calls.map((c) => c.q),
    ['an'],
  );
});

test('the search waits for a pause in typing', async () => {
  const s = makeSearch();
  const t = await toShare({ search: s });
  typeInto(t, 'an');
  t.clock.tick(200);
  typeInto(t, 'ann');
  t.clock.tick(200);
  assert.strictEqual(s.calls.length, 0);
  t.clock.tick(50);
  await flush();
  assert.deepStrictEqual(
    s.calls.map((c) => c.q),
    ['ann'],
  );
});

test('clearing the box before the pause cancels the search', async () => {
  const s = makeSearch();
  const t = await toShare({ search: s });
  typeInto(t, 'an');
  typeInto(t, '');
  t.clock.tick(1000);
  await flush();
  assert.strictEqual(s.calls.length, 0);
});

test('results are listed with name and address, nothing selected, and the box announces it', async () => {
  const t = await toShare({ search: makeSearch() });
  const input = inputOf(t);
  assert.strictEqual(input.getAttribute('role'), 'combobox');
  assert.strictEqual(input.getAttribute('aria-expanded'), 'false');
  await search(t, 'an');
  assert.deepStrictEqual(suggestRows(t), ANN);
  assert.strictEqual(listHidden(t), false);
  assert.strictEqual(input.getAttribute('aria-expanded'), 'true');
  assert.deepStrictEqual(
    t.cls('ss-suggest-item').map((li) => li.getAttribute('aria-selected')),
    ['false', 'false', 'false'],
  );
});

test('Searching people shows only while there is nothing else to list', async () => {
  const s = gatedSearch();
  const t = await toShare({ search: s });
  await search(t, 'an');
  assert.strictEqual(t.cls('ss-suggest-busy').length, 1);
  assert(t.text().includes('Searching people...'));
  assert.strictEqual(t.cls('ss-suggest-item').length, 0);
  s.pending[0].resolve(clone(PEOPLE));
  await flush();
  assert.strictEqual(t.cls('ss-suggest-busy').length, 0);
  assert.strictEqual(t.cls('ss-suggest-item').length, 3);
  await search(t, 'ann');
  assert.strictEqual(s.pending.length, 2);
  assert.strictEqual(t.cls('ss-suggest-busy').length, 0, 'the earlier results stay up');
  assert.deepStrictEqual(suggestRows(t), ANN);
});

test('a newer search aborts the older request and drops its late answer', async () => {
  const s = gatedSearch();
  const t = await toShare({ search: s });
  await search(t, 'an');
  assert.strictEqual(s.calls[0].signal.aborted, false);
  await search(t, 'ann');
  assert.strictEqual(s.calls[0].signal.aborted, true);
  assert.strictEqual(s.calls[1].signal.aborted, false);
  s.pending[0].resolve([{ name: 'Stale Person', email: 'stale@contoso.com' }]);
  await flush();
  assert(!t.text().includes('Stale'));
  s.pending[1].resolve(clone(PEOPLE));
  await flush();
  assert.deepStrictEqual(suggestRows(t), ANN);
});

test('clearing the box aborts the request and closes the list', async () => {
  const s = gatedSearch();
  const t = await toShare({ search: s });
  await search(t, 'an');
  typeInto(t, '');
  assert.strictEqual(s.calls[0].signal.aborted, true);
  assert.strictEqual(listHidden(t), true);
  s.pending[0].resolve(clone(PEOPLE));
  await flush();
  assert.strictEqual(listHidden(t), true);
});

test('an answered query is cached, whatever the case, and needs no new request', async () => {
  const s = makeSearch();
  const t = await toShare({ search: s });
  await search(t, 'an');
  typeInto(t, '');
  typeInto(t, 'AN');
  assert.deepStrictEqual(suggestRows(t), ANN);
  t.clock.tick(1000);
  await flush();
  assert.strictEqual(s.calls.length, 1);
});

test('a failed search is not cached, so typing it again asks again', async () => {
  const s = makeSearch((q, signal, n) =>
    n === 1 ? Promise.reject(new Error('offline')) : Promise.resolve(clone(PEOPLE)),
  );
  const t = await toShare({ search: s });
  await search(t, 'an');
  assert.strictEqual(listHidden(t), true);
  assert.strictEqual(t.cls('ss-suggest-item').length, 0);
  await search(t, 'an');
  assert.strictEqual(s.calls.length, 2);
  assert.deepStrictEqual(suggestRows(t), ANN);
});

test('a typed address that is not in the results gets an Add row, even before the search returns', async () => {
  const t = await toShare({ search: makeSearch(() => Promise.resolve([])) });
  typeInto(t, 'new.person@contoso.com');
  assert.deepStrictEqual(suggestRows(t), [['Add new.person@contoso.com']]);
  t.clock.tick(250);
  await flush();
  assert.deepStrictEqual(suggestRows(t), [['Add new.person@contoso.com']]);
  const e = t.dom.fire(t.cls('ss-suggest-item')[0], 'mousedown');
  assert.strictEqual(e.prevented, true);
  assert.deepStrictEqual(chipNames(t), ['new.person@contoso.com']);
  assert.strictEqual(inputOf(t).value, '');
  assert.strictEqual(listHidden(t), true);
});

test('no Add row when the address is already listed or already a chip', async () => {
  const s = makeSearch(() => Promise.resolve([{ name: 'Ann Lee', email: 'Ann.Lee@contoso.com' }]));
  const t = await toShare({ search: s });
  await search(t, 'ann.lee@contoso.com');
  assert.deepStrictEqual(suggestRows(t), [['Ann Lee', 'Ann.Lee@contoso.com']]);
  enter(t, 'ann.lee@contoso.com');
  typeInto(t, 'ann.lee@contoso.com');
  assert.deepStrictEqual(suggestRows(t), []);
});

test('picking a result adds a chip with the name and hides that person from the next list', async () => {
  const t = await toShare({ search: makeSearch() });
  await search(t, 'an');
  const e = t.dom.fire(t.cls('ss-suggest-item')[0], 'mousedown');
  assert.strictEqual(e.prevented, true);
  assert.deepStrictEqual(chipNames(t), ['Ann Lee']);
  assert.strictEqual(t.cls('ss-chip')[0].getAttribute('title'), 'ann.lee@contoso.com');
  assert.strictEqual(inputOf(t).value, '');
  typeInto(t, 'an');
  assert.deepStrictEqual(suggestRows(t), ANN.slice(1));
});

test('arrow keys move through the results, wrap around, and Enter picks the active one', async () => {
  const t = await toShare({ search: makeSearch() });
  await search(t, 'an');
  const active = () => t.cls('ss-suggest-item').map((li) => li.getAttribute('aria-selected'));
  let e = key(t, 'ArrowDown');
  assert.strictEqual(e.prevented, true);
  assert.deepStrictEqual(active(), ['true', 'false', 'false']);
  assert(t.dom.hasClass(t.cls('ss-suggest-item')[0], 'is-active'));
  assert.strictEqual(
    inputOf(t).getAttribute('aria-activedescendant'),
    t.cls('ss-suggest-item')[0].id,
  );
  key(t, 'ArrowUp');
  assert.deepStrictEqual(active(), ['false', 'false', 'true']);
  key(t, 'ArrowDown');
  key(t, 'ArrowDown');
  assert.deepStrictEqual(active(), ['false', 'true', 'false']);
  e = key(t, 'Enter');
  assert.strictEqual(e.prevented, true);
  assert.deepStrictEqual(chipNames(t), ['Anna Wu']);
});

test('Enter turns a typed address into a chip, lower-cased', async () => {
  const t = await toShare({ search: makeSearch() });
  const e = enter(t, 'Bob@Contoso.com');
  assert.strictEqual(e.prevented, true);
  assert.deepStrictEqual(chipNames(t), ['bob@contoso.com']);
  assert.strictEqual(inputOf(t).value, '');
  enter(t, 'bob@contoso.com');
  assert.deepStrictEqual(chipNames(t), ['bob@contoso.com'], 'the same address is not added twice');
  assert.strictEqual(enter(t, '').prevented, false);
});

test('a comma or semicolon commits what was typed before it', async () => {
  const t = await toShare({ search: makeSearch() });
  typeInto(t, 'a@x.com, b@x.com;');
  assert.deepStrictEqual(chipNames(t), ['a@x.com', 'b@x.com']);
  assert.strictEqual(inputOf(t).value, '');
  typeInto(t, 'c@x.com, leftover');
  assert.deepStrictEqual(chipNames(t), ['a@x.com', 'b@x.com', 'c@x.com']);
  assert.strictEqual(inputOf(t).value, 'leftover');
  assert.strictEqual(fieldError(t), '"leftover" is not a valid email address.');
});

test('Backspace in an empty box removes the last chip, and the x on a chip removes that one', async () => {
  const t = await toShare({ search: makeSearch() });
  enter(t, 'a@x.com');
  enter(t, 'b@x.com');
  enter(t, 'c@x.com');
  const e = key(t, 'Backspace');
  assert.strictEqual(e.prevented, true);
  assert.deepStrictEqual(chipNames(t), ['a@x.com', 'b@x.com']);
  inputOf(t).value = 'typ';
  assert.strictEqual(key(t, 'Backspace').prevented, false);
  assert.deepStrictEqual(chipNames(t), ['a@x.com', 'b@x.com']);
  inputOf(t).value = '';
  t.dom
    .find(t.root(), (el) => el.getAttribute && el.getAttribute('aria-label') === 'Remove a@x.com')
    .click();
  assert.deepStrictEqual(chipNames(t), ['b@x.com']);
});

test('a chip is flagged as outside the organization only once the directory has shown the domains', async () => {
  const t = await toShare({ search: makeSearch() });
  enter(t, 'outsider@gmail.com');
  assert.strictEqual(t.cls('ss-chip')[0].className, 'ss-chip');
  assert.deepStrictEqual(noticeTitles(t), []);
  await search(t, 'an');
  assert.strictEqual(t.cls('ss-chip')[0].className, 'ss-chip is-warn');
  assert.strictEqual(
    t.cls('ss-chip')[0].getAttribute('title'),
    'outsider@gmail.com (outside your organization)',
  );
  enter(t, 'ann.lee@contoso.com');
  assert.deepStrictEqual(
    t.cls('ss-chip').map((c) => c.className),
    ['ss-chip is-warn', 'ss-chip'],
  );
  assert.deepStrictEqual(noticeTitles(t), ['May need adding in OneDrive']);
  assert(
    t
      .text()
      .includes(
        'outsider@gmail.com is outside your organization, so access may not be given automatically. They still get the email. You can add them to the folder in OneDrive afterwards.',
      ),
  );
  enter(t, 'other@yahoo.com');
  assert(t.text().includes('outsider@gmail.com, other@yahoo.com are outside your organization'));
  t.dom
    .find(
      t.root(),
      (el) => el.getAttribute && el.getAttribute('aria-label') === 'Remove outsider@gmail.com',
    )
    .click();
  t.dom
    .find(
      t.root(),
      (el) => el.getAttribute && el.getAttribute('aria-label') === 'Remove other@yahoo.com',
    )
    .click();
  assert.deepStrictEqual(noticeTitles(t), []);
});

test('a chip typed as an address takes the name the directory later reports', async () => {
  const t = await toShare({ search: makeSearch() });
  enter(t, 'ann.lee@contoso.com');
  assert.deepStrictEqual(chipNames(t), ['ann.lee@contoso.com']);
  await search(t, 'an');
  assert.deepStrictEqual(chipNames(t), ['Ann Lee']);
});

test('text that is not an address stays in the box with an error', async () => {
  const t = await toShare({ search: makeSearch() });
  enter(t, 'nobody');
  assert.strictEqual(fieldError(t), '"nobody" is not a valid email address.');
  assert.strictEqual(inputOf(t).value, 'nobody');
  assert.strictEqual(inputOf(t).getAttribute('aria-invalid'), 'true');
  assert.deepStrictEqual(chipNames(t), []);
});

test('adding a chip clears the error', async () => {
  const t = await toShare({ search: makeSearch() });
  enter(t, 'nobody');
  assert.notStrictEqual(fieldError(t), '');
  inputOf(t).value = '';
  enter(t, 'a@x.com');
  assert.strictEqual(fieldError(t), '');
});

test('without a search function the box still takes addresses and never opens a list', async () => {
  const t = await toShare({});
  const input = inputOf(t);
  assert.strictEqual(input.getAttribute('role'), null);
  typeInto(t, 'an');
  t.clock.tick(1000);
  await flush();
  assert.strictEqual(listHidden(t), true);
  enter(t, 'a@x.com');
  assert.deepStrictEqual(chipNames(t), ['a@x.com']);
});

test('Share and review email waits for a person, and typed text alone does not count', async () => {
  const t = await toShare({});
  const send = () => t.btn('Share and review email').disabled;
  assert.strictEqual(send(), true);
  typeInto(t, 'x');
  assert.strictEqual(send(), true);
  typeInto(t, '');
  enter(t, 'a@x.com');
  assert.strictEqual(send(), false);
  t.dom
    .find(t.root(), (el) => el.getAttribute && el.getAttribute('aria-label') === 'Remove a@x.com')
    .click();
  assert.strictEqual(send(), true);
});

test('a private folder shows no already-shared notice', async () => {
  const t = await toShare({});
  assert.deepStrictEqual(noticeTitles(t), []);
});

test('an already shared folder says who can use it, and sending still needs someone added', async () => {
  const wording = [
    [
      LIBRARY,
      'Everyone with access to Contoso Team can already use it. Add people only to include them in the message.',
    ],
    [
      { kind: 'org' },
      'Everyone in your organization can already use it. Add people only to include them in the message.',
    ],
    [
      { kind: 'folder' },
      'The people this folder is shared with can already use it. Add people only to include them in the message.',
    ],
  ];
  for (const [audience, text] of wording) {
    const t = await open({
      get: (url) => (url.includes('/share/check') ? json(checkBody(audience)) : undefined),
    });
    const box = t.checkbox();
    box.checked = true;
    t.dom.fire(box, 'change');
    await t.press('Next');
    assert.deepStrictEqual(noticeTitles(t), ['People can already use it']);
    assert(t.text().includes(text), text);
    assert.strictEqual(t.btn('Share and review email').disabled, true);
  }
});

test('Escape closes an open suggestion list first and the modal second', async () => {
  const t = await toShare({ search: makeSearch() });
  await search(t, 'an');
  assert.strictEqual(listHidden(t), false);
  const e = t.dom.key('Escape');
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(listHidden(t), true);
  assert(t.root());
  t.dom.key('Escape');
  assert.strictEqual(t.root(), null);
});

test('Back keeps the chips for when I return', async () => {
  const t = await toShare({ search: makeSearch() });
  enter(t, 'a@x.com');
  enter(t, 'b@x.com');
  await t.press('Back');
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Save to');
  await t.press('Next');
  assert.deepStrictEqual(chipNames(t), ['a@x.com', 'b@x.com']);
});

// ── Step 2: share and review email ────────────────────────────────────────────────

const ANN_EMAIL = 'ann.lee@contoso.com';
const DRAFT_ROUTE = '/api/skills/share/draft';
const PUBLISH_ROUTE = '/api/skills/share/publish';
const PREVIEW_ROUTE = '/api/skills/share/preview';
const SEND = 'Share and review email';
const DEFAULT_NOTE = "Hi, I'm sharing the skill Weekly Report with you.";

// who: 'ann' picks Ann Lee from the directory (a named chip); anything else is
// typed as an address. opts.pick chooses a recent folder, opts.ack ticks the box.
async function toSend(opts, who) {
  opts = Object.assign({ search: makeSearch() }, opts);
  const t = await open(opts);
  if (opts.pick) await pickRadio(t, opts.pick);
  if (opts.ack) {
    const box = t.checkbox();
    box.checked = true;
    t.dom.fire(box, 'change');
  }
  await t.press('Next');
  for (const w of who || ['ann']) {
    if (w === 'ann') {
      await search(t, 'an');
      t.dom.fire(t.cls('ss-suggest-item')[0], 'mousedown');
    } else {
      enter(t, w);
    }
  }
  await flush();
  return t;
}

const publishWith = (over) => (url) =>
  url === PUBLISH_ROUTE ? json(Object.assign(clone(PUBLISHED), over)) : undefined;
const failOn = (route, status, code, message) => (url) =>
  url === route ? fail(status, code, message) : undefined;
const draftReply = (id) => ({
  drafts: [{ id, to: [ANN_EMAIL], data: { draft_id: id } }],
  unmatched: [],
});
const approves = (t) => t.calls.post.filter((p) => p.url.endsWith('/approve'));

// Holds the request for each listed route until the test releases it.
function gated(routes) {
  const pending = {};
  const fn = (url) => {
    if (routes.indexOf(url) === -1) return undefined;
    const d = defer();
    (pending[url] = pending[url] || []).push(d);
    return d.promise;
  };
  fn.pending = pending;
  return fn;
}
const sendStatus = (t) => t.one('ss-status').textContent;
const errorBox = (t) => t.cls('ss-audience').filter((b) => t.dom.hasClass(b, 'is-blocked'));
const alertText = (t) =>
  t
    .cls('ss-error')
    .map((p) => p.textContent)
    .filter(Boolean);
const msgBox = (t) => t.dom.find(t.root(), (el) => el.tag === 'textarea' && el.id === 'ss-message');
const noteBox = (t) => t.dom.find(t.root(), (el) => el.tag === 'textarea' && el.id === 'ss-note');
const sendBtn = (t) => t.btn(SEND);
const chipX = (t, email) =>
  t.dom.find(
    t.root(),
    (el) => el.getAttribute && el.getAttribute('aria-label') === 'Remove ' + email,
  );
const FOLDER_FAULTS = ['not_yours', 'forbidden', 'not_found', 'invalid', 'audience_unacknowledged'];
const publishCalls = (t) => t.calls.post.filter((p) => p.url === PUBLISH_ROUTE);
const publishedPeople = (t) => publishCalls(t).map((p) => p.payload.people);

test('opening the screen lists each person as Can view and shows the whole message before anything is saved', async () => {
  const t = await toSend({}, ['ann', 'bob@contoso.com']);
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
  assert.deepStrictEqual(
    t.cls('ss-step').map((b) => b.textContent),
    ['Save', '2Share'],
  );
  assert.strictEqual(t.one('is-current').textContent, '2Share');
  assert.deepStrictEqual(
    t.cls('ss-to-row').map((r) => r.textContent),
    ['Ann Lee ' + ANN_EMAIL + 'Can view', 'bob@contoso.com' + 'Can view'],
  );
  assert.deepStrictEqual(
    t.cls('ss-to-role').map((r) => [r.tag, r.textContent]),
    [
      ['span', 'Can view'],
      ['span', 'Can view'],
    ],
  );
  assert.strictEqual(noteBox(t).value, DEFAULT_NOTE);
  assert.notStrictEqual(noteBox(t).readOnly, true);
  assert.strictEqual(msgBox(t).readOnly, true);
  assert.strictEqual(msgBox(t).value, PREVIEW.message);
  assert(msgBox(t).value.includes('(link added when you send)'));
  assert.strictEqual(t.one('ss-link-text').textContent, 'Added when you share');
  assert(t.text().includes('Copying the link also gives these people access.'));
  assert(t.text().includes('These people can open the skill and will get this email.'));
  assert.strictEqual(sendBtn(t).disabled, false);
  assert.strictEqual(t.btn('Copy link').disabled, false);
  assert.ok(t.calls.get.includes(PREVIEW_ROUTE + '?skill_id=weekly-report&provider=onedrive'));
  assert.deepStrictEqual(t.calls.post, [], 'nothing is saved by opening the screen');
});

test('opening Share and going Back do not save or give access', async () => {
  const t = await toSend({}, ['bob@contoso.com']);
  assert.deepStrictEqual(t.calls.post, []);
  await t.press('Back');
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Save to');
  await t.press('Next');
  assert.deepStrictEqual(t.calls.post, []);
  assert.strictEqual(t.calls.refresh, 0);
});

test('with nobody added the send is off and so are the people lines', async () => {
  const t = await toSend({ get: lockedLocations }, []);
  assert.strictEqual(sendBtn(t).disabled, true);
  assert.strictEqual(t.cls('ss-to-row').length, 0);
  assert.strictEqual(t.one('ss-access').hidden, true);
  sendBtn(t).click();
  await flush();
  assert.deepStrictEqual(t.calls.post, []);
});

test('the send stays off until the message has loaded, and Try again loads it', async () => {
  let n = 0;
  const t = await toSend({
    get: (url) => {
      if (!url.startsWith(PREVIEW_ROUTE)) return undefined;
      n += 1;
      return n === 1 ? fail(500, 'boom', 'Could not read the skill.') : undefined;
    },
  });
  assert(alertText(t).includes('Could not read the skill.'));
  assert.strictEqual(sendBtn(t).disabled, true);
  assert.strictEqual(msgBox(t).value, '');
  await t.press('Try again');
  assert.strictEqual(msgBox(t).value, PREVIEW.message);
  assert.strictEqual(sendBtn(t).disabled, false);
  assert.strictEqual(n, 2);
});

test('a preview that never arrives says so with the generic text', async () => {
  const t = await toSend({
    get: (url) => {
      if (url.startsWith(PREVIEW_ROUTE)) throw new Error('offline');
    },
  });
  assert(alertText(t).includes('Could not load the message. Try again.'));
  assert.strictEqual(sendBtn(t).disabled, true);
});

test('every click saves with exactly the people on screen then, with no cached list', async () => {
  const t = await toSend({ post: failOn(PUBLISH_ROUTE, 500, 'boom', 'Nope') }, ['ann']);
  await t.press(SEND);
  enter(t, 'bob@contoso.com');
  await t.press(SEND);
  chipX(t, ANN_EMAIL).click();
  await t.press(SEND);
  assert.deepStrictEqual(publishedPeople(t), [
    [ANN_EMAIL],
    [ANN_EMAIL, 'bob@contoso.com'],
    ['bob@contoso.com'],
  ]);
});

// ── Provider choice, GitHub invitations, Git ──────────────────────────────

const GIT_ROUTE = '/api/skills/share/git';
const providerCalls = (t) => t.calls.get.filter((u) => u.startsWith('/api/skills/share/provider'));
const selectedProv = (t) =>
  t
    .radios()
    .filter((r) => r.name === 'ss-provider' && r.checked)
    .map((r) => r.value);
const provRadio = (t, kind) => t.radios().find((r) => r.name === 'ss-provider' && r.value === kind);
const inviteBox = (t) => t.one('ss-invite');
const inviteBoxCheck = (t) => {
  const box = inviteBox(t);
  return box ? t.dom.find(box, (el) => el.tag === 'input' && el.type === 'checkbox') : null;
};

test('Share opens with the provider the audience rule picked and asks who it is once', async () => {
  const t = await toSend({}, ['ann']);
  const calls = providerCalls(t);
  assert(calls.length >= 1);
  assert.ok(calls[calls.length - 1].includes('scope=people'));
  assert.ok(calls[calls.length - 1].includes('people=' + encodeURIComponent(ANN_EMAIL)));
  assert.strictEqual(
    calls.filter((u) => u.includes('prefer=')).length,
    0,
    'never a preference nobody chose',
  );
  assert.deepStrictEqual(selectedProv(t), ['onedrive']);
  assert(t.one('ss-provider-title').textContent === 'Share through OneDrive');
  assert.strictEqual(t.cls('ss-provider').length, 1);
});

test('switching to GitHub asks the server again and the message is loaded for GitHub', async () => {
  const t = await toSend({}, ['ann']);
  const r = provRadio(t, 'github');
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
  const calls = providerCalls(t);
  assert(calls[calls.length - 1].includes('prefer=github'));
  assert.deepStrictEqual(selectedProv(t), ['github']);
  assert.ok(
    t.calls.get.includes(PREVIEW_ROUTE + '?skill_id=weekly-report&provider=github'),
    'the preview names GitHub: ' + t.calls.get.join(' | '),
  );
  assert(msgBox(t).value.includes('in GitHub:'));
  assert(msgBox(t).value.includes('in OneDrive:') === false);
});

test('switching back to OneDrive loads the OneDrive message again', async () => {
  const t = await toSend({}, ['ann']);
  let r = provRadio(t, 'github');
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
  r = provRadio(t, 'onedrive');
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
  const calls = providerCalls(t);
  assert(calls[calls.length - 1].includes('prefer=onedrive'));
  assert.ok(t.calls.get.includes(PREVIEW_ROUTE + '?skill_id=weekly-report&provider=onedrive'));
  assert.strictEqual(msgBox(t).value, PREVIEW.message);
});

test('a GitHub share lists who will be invited and needs the confirmation before sending', async () => {
  const t = await toSend(
    { get: (url) => (url.includes('prefer=github') ? json(clone(PROVIDER_GH)) : undefined) },
    ['ann'],
  );
  const r = provRadio(t, 'github');
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
  const box = inviteBox(t);
  assert(box, 'the invitation dialog shows');
  assert(box.textContent.includes('GitHub emails the invitations'));
  assert(
    box.textContent.includes(
      'GitHub will email an invitation to each person you add. AI Gator does not send these emails.',
    ),
  );
  assert(box.textContent.includes('Will be invited: Ann Lee'));
  assert.strictEqual(inviteBoxCheck(t).checked, false);
  assert.strictEqual(sendBtn(t).disabled, true, 'nothing sends before the confirmation');
  inviteBoxCheck(t).checked = true;
  t.dom.fire(inviteBoxCheck(t), 'change');
  await flush();
  assert.strictEqual(sendBtn(t).disabled, false);
});

test('the publish request for GitHub carries the provider and the invitation confirmation', async () => {
  const t = await toSend(
    { get: (url) => (url.includes('prefer=github') ? json(clone(PROVIDER_GH)) : undefined) },
    ['ann'],
  );
  const r = provRadio(t, 'github');
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
  inviteBoxCheck(t).checked = true;
  t.dom.fire(inviteBoxCheck(t), 'change');
  await flush();
  await t.press(SEND);
  const call = publishCalls(t)[0];
  assert.strictEqual(call.payload.provider, 'github');
  assert.strictEqual(call.payload.invitation_ack, true);
});

test('a OneDrive share does not ask GitHub to invite anyone', async () => {
  const t = await toSend({}, ['ann']);
  await t.press(SEND);
  const call = publishCalls(t)[0];
  assert.strictEqual(call.payload.provider, 'onedrive');
  assert.strictEqual('invitation_ack' in call.payload, false);
});

test('Share asks the server once whether this machine has Git', async () => {
  const t = await toSend({}, ['ann']);
  assert.deepStrictEqual(
    t.calls.get.filter((u) => u === GIT_ROUTE),
    [GIT_ROUTE],
  );
});

test('no Git on this machine stops a GitHub share and shows where to get it', async () => {
  const t = await toSend(
    {
      get: (url) => {
        if (url === GIT_ROUTE) return json(clone(GIT_MISSING));
        if (url.includes('prefer=github')) return json(clone(PROVIDER_GH));
        return undefined;
      },
    },
    ['ann'],
  );
  let r = provRadio(t, 'github');
  r.checked = true;
  t.dom.fire(r, 'change');
  await flush();
  const prompt = t.cls('ss-audience').find((b) => b.textContent.includes('Publishing needs Git'));
  assert(prompt, 'the install prompt shows: ' + t.text());
  assert(prompt.textContent.includes('Install Git, then try again. Nothing has been shared yet.'));
  const link = t.dom.find(prompt, (el) => el.tag === 'a');
  assert.strictEqual(link.href, 'https://git-scm.com/download/win');
  assert.strictEqual(link.textContent, 'Get Git for Windows');
  inviteBoxCheck(t).checked = true;
  t.dom.fire(inviteBoxCheck(t), 'change');
  await flush();
  assert.strictEqual(sendBtn(t).disabled, true, 'nothing sends without Git');
});

test('no Git leaves a OneDrive share alone', async () => {
  const t = await toSend(
    { get: (url) => (url === GIT_ROUTE ? json(clone(GIT_MISSING)) : undefined) },
    ['ann'],
  );
  assert.strictEqual(sendBtn(t).disabled, false);
});

test('a save that finds Git missing says so with the install help from the server', async () => {
  const t = await toSend(
    {
      post: (url) =>
        url === PUBLISH_ROUTE
          ? json(
              {
                detail: {
                  error: 'git_missing',
                  message: 'Publishing needs Git.',
                  install: clone(GIT_MISSING.install),
                },
              },
              422,
            )
          : undefined,
    },
    ['ann'],
  );
  await t.press(SEND);
  const prompt = t.cls('ss-audience').find((b) => b.textContent.includes('Publishing needs Git'));
  assert(prompt, 'the install prompt shows: ' + t.text());
  const link = t.dom.find(prompt, (el) => el.tag === 'a');
  assert.strictEqual(link.href, 'https://git-scm.com/download/win');
  assert.deepStrictEqual(approves(t), []);
});

test('the save request carries the skill, the folder as no root for the default, and no acknowledgement', async () => {
  const t = await toSend({}, ['ann', 'bob@contoso.com']);
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.post[0], {
    url: PUBLISH_ROUTE,
    payload: {
      skill_id: 'weekly-report',
      people: [ANN_EMAIL, 'bob@contoso.com'],
      root: null,
      audience_ack: false,
      inventory_digest: 'inv-1',
      provider: 'onedrive',
    },
  });
});

test('the exact files, and what is left out, are listed before anything is saved', async () => {
  const t = await toSend({}, ['ann']);
  const text = t.cls('ss-files')[0].textContent;
  assert.ok(text.includes('SKILL.md (120 B)'));
  assert.ok(text.includes('notes/ref.md (2 KB)'));
  assert.ok(text.includes('.env: left out (hidden file)'));
  assert.strictEqual(publishCalls(t).length, 0);
});

test('nothing can be sent until the file list has loaded', async () => {
  const g = gated(['/api/skills/share/inventory']);
  const t = await toSend({ get: (url) => g(url.split('?')[0]) }, ['ann']);
  assert.strictEqual(sendBtn(t).disabled, true);
  g.pending['/api/skills/share/inventory'][0].resolve(json(clone(INVENTORY)));
  await flush();
  assert.strictEqual(sendBtn(t).disabled, false);
});

test('a file list that changed is reloaded and the save is not retried on its own', async () => {
  let served = 0;
  const t = await toSend(
    {
      get: (url) =>
        url.startsWith('/api/skills/share/inventory')
          ? json(Object.assign(clone(INVENTORY), { inventory_digest: 'inv-' + ++served }))
          : undefined,
      post: failOn(
        PUBLISH_ROUTE,
        409,
        'content_changed',
        'The skill changed. Review the files again.',
      ),
    },
    ['ann'],
  );
  await t.press(SEND);
  await flush();
  assert.strictEqual(publishCalls(t).length, 1);
  assert.strictEqual(publishCalls(t)[0].payload.inventory_digest, 'inv-1');
  assert.strictEqual(served, 2);
  assert.ok(alertText(t).some((m) => m.includes('Review the files again')));
});

test('a recent folder is sent as its drive and folder ids', async () => {
  const t = await toSend({ pick: 1 });
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.post[0].payload.root, { drive_id: 'b!team', folder_id: 'f1' });
});

test('a skill locked to its folder is saved with no root', async () => {
  const t = await toSend({ get: lockedLocations });
  await t.press(SEND);
  assert.strictEqual(t.calls.post[0].payload.root, null);
});

test('a ticked acknowledgement is passed on', async () => {
  const t = await toSend({
    get: (url) => (url.includes('/share/check') ? json(checkBody(LIBRARY)) : undefined),
    ack: true,
  });
  await t.press(SEND);
  assert.strictEqual(t.calls.post[0].payload.audience_ack, true);
});

test('one click saves, drafts, hands the draft to the review card and closes, in that order', async () => {
  const t = await toSend({
    post: (url) => (url === DRAFT_ROUTE ? json(draftReply('xyz')) : undefined),
  });
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.order, ['publish', 'draft', 'card', 'drawer']);
  assert.deepStrictEqual(t.calls.cards, [{ type: 'email-send', data: { draft_id: 'xyz' } }]);
  assert.strictEqual(t.root(), null);
  assert.deepStrictEqual(t.calls.alerts, []);
  assert.strictEqual(t.calls.refresh, 1);
});

test('the drawer closes after the draft card so the user sees it, not just the share shell', async () => {
  const t = await toSend({
    post: (url) => (url === DRAFT_ROUTE ? json(draftReply('xyz')) : undefined),
  });
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.order, ['publish', 'draft', 'card', 'drawer']);
  assert.strictEqual(t.calls.cards.length, 1);
});

test('the modal never approves or toasts a send, whoever the email is for', async () => {
  for (const who of [['ann'], ['bob@contoso.com'], ['ann', 'bob@contoso.com', 'cy@contoso.com']]) {
    const t = await toSend({}, who);
    await t.press(SEND);
    assert.strictEqual(approves(t).length, 0);
    assert.deepStrictEqual(t.calls.toasts, []);
    assert.strictEqual(t.calls.cards.length, 1);
    assert.strictEqual(t.root(), null);
  }
});

test('the draft carries the people with names, the saved message, and the note as written', async () => {
  const t = await toSend({}, ['ann', 'bob@contoso.com']);
  assert.strictEqual(noteBox(t).value, DEFAULT_NOTE);
  noteBox(t).value = 'Thought you would like this.\nTry it Friday.';
  t.dom.fire(noteBox(t), 'input');
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.post[1], {
    url: DRAFT_ROUTE,
    payload: {
      skill_id: 'weekly-report',
      channel: 'email',
      people: [{ name: 'Ann Lee', email: ANN_EMAIL }, { email: 'bob@contoso.com' }],
      message: PUBLISHED.message,
      message_html: PUBLISHED.message_html,
      note: 'Thought you would like this.\nTry it Friday.',
    },
  });
});

test('the default note goes into the draft when it is left alone, and an emptied one goes as nothing', async () => {
  const a = await toSend({});
  await a.press(SEND);
  assert.strictEqual(a.calls.post[1].payload.note, DEFAULT_NOTE);
  const b = await toSend({});
  noteBox(b).value = '';
  b.dom.fire(noteBox(b), 'input');
  await b.press(SEND);
  assert.strictEqual(b.calls.post[1].payload.note, '');
});

test('the note is limited to what the server accepts', async () => {
  const t = await toSend({});
  assert.strictEqual(noteBox(t).getAttribute('maxlength'), '1000');
});

test('Enter in the people field never sends, with or without text in it', async () => {
  const t = await toSend({}, ['ann']);
  enter(t, 'bob@contoso.com');
  enter(t, '');
  const e = t.dom.fire(inputOf(t), 'keydown', { key: 'Enter' });
  assert.strictEqual(e.prevented, false);
  t.dom.key('Enter');
  await flush();
  assert.deepStrictEqual(t.calls.post, []);
  assert.deepStrictEqual(chipNames(t), ['Ann Lee', 'bob@contoso.com']);
  assert(t.root());
});

test('text typed but not yet a chip is turned into one and nothing is sent', async () => {
  const t = await toSend({}, ['ann']);
  typeInto(t, 'carol@contoso.com');
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.post, []);
  assert.deepStrictEqual(
    t.cls('ss-to-row').map((r) => r.textContent),
    ['Ann Lee ' + ANN_EMAIL + 'Can view', 'carol@contoso.com' + 'Can view'],
  );
  await t.press(SEND);
  assert.deepStrictEqual(publishedPeople(t), [[ANN_EMAIL, 'carol@contoso.com']]);
});

test('text that is not an address stops the send and stays in the box', async () => {
  const t = await toSend({}, ['ann']);
  typeInto(t, 'nobody');
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.post, []);
  assert.strictEqual(fieldError(t), '"nobody" is not a valid email address.');
});

test('while sending everything is off and a second click does nothing', async () => {
  const g = gated([PUBLISH_ROUTE, DRAFT_ROUTE]);
  const t = await toSend({ post: g });
  sendBtn(t).click();
  await flush();
  assert.strictEqual(sendStatus(t), 'Saving the skill and giving access...');
  assert.strictEqual(sendBtn(t).disabled, true);
  assert.strictEqual(t.btn('Back').disabled, true);
  assert.strictEqual(t.btn('Copy link').disabled, true);
  assert.strictEqual(noteBox(t).disabled, true);
  assert.strictEqual(inputOf(t).disabled, true);
  assert.strictEqual(chipX(t, ANN_EMAIL).disabled, true);
  sendBtn(t).click();
  t.btn('Copy link').click();
  t.btn('Back').click();
  chipX(t, ANN_EMAIL).click();
  await flush();
  assert.strictEqual(g.pending[PUBLISH_ROUTE].length, 1);
  assert.strictEqual(t.calls.post.length, 1);
  assert(sendBtn(t), 'still on the Share screen');
  assert.deepStrictEqual(chipNames(t), ['Ann Lee']);
  g.pending[PUBLISH_ROUTE][0].resolve(json(clone(PUBLISHED)));
  await flush();
  assert.strictEqual(sendStatus(t), 'Preparing the email...');
  assert.strictEqual(msgBox(t).value, PUBLISHED.message);
  sendBtn(t).click();
  await flush();
  assert.strictEqual(t.calls.post.length, 2);
  g.pending[DRAFT_ROUTE][0].resolve(json(clone(DRAFT)));
  await flush();
  assert.strictEqual(t.root(), null);
  assert.deepStrictEqual(t.calls.order, ['publish', 'draft', 'card', 'drawer']);
});

test('the buttons come back after a failure', async () => {
  const t = await toSend({ post: failOn(PUBLISH_ROUTE, 500, 'boom', 'Nope') });
  await t.press('Copy link');
  assert.strictEqual(sendStatus(t), '');
  assert.strictEqual(t.btn('Back').disabled, false);
  assert.strictEqual(t.btn('Copy link').disabled, false);
  assert.strictEqual(sendBtn(t).disabled, false);
  assert.strictEqual(inputOf(t).disabled, false);
  assert.strictEqual(noteBox(t).disabled, false);
  assert.deepStrictEqual(t.clip.written, []);
});

// Access stops

test('when access could not be given to someone it stops before any draft and says who', async () => {
  const t = await toSend({ post: publishWith({ ungranted: ['x@gmail.com'] }) }, [
    'ann',
    'x@gmail.com',
  ]);
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.order, ['publish']);
  assert(
    t.text().includes('Access given to Ann Lee. Not given to x@gmail.com. Email not sent yet.'),
  );
  assert(t.btn('Remove x@gmail.com and continue'));
  assert(t.btn('Continue anyway'));
  assert.deepStrictEqual(t.calls.toasts, []);
  assert(t.root());
  assert.strictEqual(sendBtn(t).disabled, false);
});

test('the stop names everyone when nobody was given access, and offers only Continue anyway', async () => {
  const t = await toSend({ post: publishWith({ ungranted: ['x@gmail.com', 'y@yahoo.com'] }) }, [
    'x@gmail.com',
    'y@yahoo.com',
  ]);
  await t.press(SEND);
  assert(t.text().includes('Not given to x@gmail.com, y@yahoo.com. Email not sent yet.'));
  assert(!t.text().includes('Access given to'));
  assert.strictEqual(t.btn('Remove x@gmail.com, y@yahoo.com and continue'), null);
  assert(t.btn('Continue anyway'));
});

test('Remove and continue drops them and runs the whole send again with the people left', async () => {
  let n = 0;
  const t = await toSend(
    {
      post: (url) => {
        if (url !== PUBLISH_ROUTE) return undefined;
        n += 1;
        return json(Object.assign(clone(PUBLISHED), { ungranted: n === 1 ? ['x@gmail.com'] : [] }));
      },
    },
    ['ann', 'x@gmail.com'],
  );
  await t.press(SEND);
  await t.press('Remove x@gmail.com and continue');
  assert.deepStrictEqual(publishedPeople(t), [[ANN_EMAIL, 'x@gmail.com'], [ANN_EMAIL]]);
  assert.deepStrictEqual(t.calls.order, ['publish', 'publish', 'draft', 'card', 'drawer']);
  assert.deepStrictEqual(t.calls.post[2].payload.people, [{ name: 'Ann Lee', email: ANN_EMAIL }]);
  assert.strictEqual(t.calls.cards.length, 1);
  assert.strictEqual(t.root(), null);
});

test('Continue anyway drafts for everyone shown', async () => {
  const t = await toSend({ post: publishWith({ ungranted: ['x@gmail.com'] }) }, [
    'ann',
    'x@gmail.com',
  ]);
  await t.press(SEND);
  await t.press('Continue anyway');
  assert.deepStrictEqual(t.calls.order, ['publish', 'publish', 'draft', 'card', 'drawer']);
  assert.deepStrictEqual(
    t.calls.post[2].payload.people.map((p) => p.email),
    [ANN_EMAIL, 'x@gmail.com'],
  );
  assert.strictEqual(t.calls.cards.length, 1);
});

test('changing the people clears the stop, so an old choice cannot send a new list', async () => {
  const t = await toSend({ post: publishWith({ ungranted: ['x@gmail.com'] }) }, [
    'ann',
    'x@gmail.com',
  ]);
  await t.press(SEND);
  enter(t, 'bob@contoso.com');
  assert.strictEqual(t.btn('Continue anyway'), null);
  assert(!t.text().includes('Email not sent yet.'));
  assert.deepStrictEqual(t.calls.order, ['publish']);
});

// Failures

test('a policy block says nobody was given access and offers no other folder', async () => {
  const t = await toSend({
    post: failOn(PUBLISH_ROUTE, 403, 'policy_blocked', 'Your organization blocks sharing.'),
  });
  await t.press(SEND);
  const boxes = errorBox(t);
  assert.strictEqual(boxes.length, 1);
  assert.strictEqual(boxes[0].getAttribute('role'), 'alert');
  assert.strictEqual(
    t.dom.byClass(boxes[0], 'ss-audience-title').textContent,
    'Nobody has been given access',
  );
  assert.strictEqual(
    t.dom.byClass(boxes[0], 'ss-audience-text').textContent,
    'Your organization blocks sharing.',
  );
  assert.strictEqual(t.btn('Choose another folder'), null);
  assert.deepStrictEqual(t.calls.order, ['publish']);
  assert.strictEqual(sendBtn(t).disabled, false);
  assert.strictEqual(t.btn('Back').disabled, false);
  assert.strictEqual(t.heading(), 'Share "weekly-report"');
});

test('a folder fault says it could not save and offers another folder, which goes back to Save', async () => {
  for (const code of FOLDER_FAULTS) {
    const t = await toSend({ post: failOn(PUBLISH_ROUTE, 400, code, 'Trouble: ' + code) });
    await t.press(SEND);
    const boxes = errorBox(t);
    assert.strictEqual(boxes.length, 1, code);
    assert.strictEqual(
      t.dom.byClass(boxes[0], 'ss-audience-title').textContent,
      'Could not save to this folder',
    );
    assert.strictEqual(t.dom.byClass(boxes[0], 'ss-audience-text').textContent, 'Trouble: ' + code);
    await t.press('Choose another folder');
    assert.strictEqual(t.cls('ss-label')[0].textContent, 'Save to', code);
    assert.strictEqual(errorBox(t).length, 0);
  }
});

test('a locked skill has no other folder to choose', async () => {
  for (const code of FOLDER_FAULTS) {
    const t = await toSend({
      get: lockedLocations,
      post: failOn(PUBLISH_ROUTE, 403, code, 'No access'),
    });
    await t.press(SEND);
    assert.strictEqual(errorBox(t).length, 1, code);
    assert.strictEqual(t.btn('Choose another folder'), null, code);
  }
});

test('any other failure shows the server message and sends nothing', async () => {
  const t = await toSend({ post: failOn(PUBLISH_ROUTE, 500, 'boom', 'The server exploded.') });
  await t.press(SEND);
  assert(alertText(t).includes('The server exploded.'));
  assert.strictEqual(t.btn('Choose another folder'), null);
  assert.strictEqual(errorBox(t).length, 0);
  assert.deepStrictEqual(t.calls.order, ['publish']);
});

test('failures with no usable message fall back to the default or the address hint', async () => {
  const bare = await toSend({
    post: (url) => (url === PUBLISH_ROUTE ? json({ detail: { error: 'boom' } }, 500) : undefined),
  });
  await bare.press(SEND);
  assert(alertText(bare).includes('Could not share this skill. Try again.'));
  const net = await toSend({
    post: (url) => {
      if (url === PUBLISH_ROUTE) throw new Error('offline');
    },
  });
  await net.press(SEND);
  assert(alertText(net).includes('Could not share this skill. Try again.'));
  const bad = await toSend({
    post: (url) => (url === PUBLISH_ROUTE ? json({ detail: [{ loc: ['body'] }] }, 422) : undefined),
  });
  await bad.press(SEND);
  assert(alertText(bad).includes('Check the email addresses and try again.'));
});

test('after a failed save the next click saves again and then carries on', async () => {
  let n = 0;
  const t = await toSend({
    post: (url) => {
      if (url !== PUBLISH_ROUTE) return undefined;
      n += 1;
      return n === 1 ? fail(500, 'boom', 'The server exploded.') : undefined;
    },
  });
  await t.press(SEND);
  assert(alertText(t).includes('The server exploded.'));
  await t.press(SEND);
  assert.strictEqual(n, 2);
  assert.deepStrictEqual(t.calls.order, ['publish', 'publish', 'draft', 'card', 'drawer']);
  assert.strictEqual(t.root(), null);
});

test('a failed draft says access was given and the email was not sent, and a retry saves again', async () => {
  let n = 0;
  const t = await toSend({
    post: (url) => {
      if (url !== DRAFT_ROUTE) return undefined;
      n += 1;
      return n === 1 ? fail(502, 'mail_down', 'Mail is down.') : undefined;
    },
  });
  await t.press(SEND);
  assert(alertText(t).includes('Access was given; email not sent. Mail is down.'));
  assert.strictEqual(t.calls.toasts.length, 0);
  assert(t.root());
  assert.strictEqual(sendBtn(t).disabled, false);
  await t.press(SEND);
  assert.deepStrictEqual(t.calls.order, ['publish', 'draft', 'publish', 'draft', 'card', 'drawer']);
});

test('a draft with no usable reply says the email was not sent and shows no card', async () => {
  for (const reply of [
    () => json({ detail: {} }, 502),
    () => {
      throw new Error('offline');
    },
    () => json({ drafts: [], unmatched: [] }),
    () => json({ drafts: [{ id: 'd1', data: {} }], unmatched: [] }),
  ]) {
    const t = await toSend({ post: (url) => (url === DRAFT_ROUTE ? reply() : undefined) });
    await t.press(SEND);
    assert(
      alertText(t).some((a) => a.startsWith('Access was given; email not sent.')),
      alertText(t).join('|'),
    );
    assert.deepStrictEqual(t.calls.cards, []);
    assert.strictEqual(approves(t).length, 0);
  }
});

// Copy link

test('Copy link saves with the people on screen, then copies the link', async () => {
  const t = await toSend({}, ['ann', 'bob@contoso.com']);
  await t.press('Copy link');
  assert.deepStrictEqual(t.calls.order, ['publish', 'copy']);
  assert.deepStrictEqual(publishedPeople(t), [[ANN_EMAIL, 'bob@contoso.com']]);
  assert.deepStrictEqual(t.clip.written, [PUBLISHED.link]);
  assert.strictEqual(t.one('ss-link-text').textContent, PUBLISHED.link);
  assert.strictEqual(sendStatus(t), 'Link copied.');
  assert.strictEqual(msgBox(t).value, PUBLISHED.message);
  assert.deepStrictEqual(t.calls.alerts, []);
  assert(!t.calls.order.includes('draft'), 'copying never drafts or sends an email');
});

test('copying twice saves twice, each time with the people then on screen', async () => {
  const t = await toSend({}, ['ann']);
  await t.press('Copy link');
  enter(t, 'bob@contoso.com');
  await t.press('Copy link');
  assert.deepStrictEqual(publishedPeople(t), [[ANN_EMAIL], [ANN_EMAIL, 'bob@contoso.com']]);
  assert.strictEqual(t.clip.written.length, 2);
});

test('when the clipboard is missing or refuses, it says to copy by hand and the link stays visible', async () => {
  for (const extra of [{ noClipboard: true }, { clipboardFails: true }]) {
    const t = await toSend(extra);
    await t.press('Copy link');
    assert(alertText(t).includes('Could not copy. Select the link and copy it.'));
    assert.strictEqual(t.one('ss-link-text').textContent, PUBLISHED.link);
    assert.notStrictEqual(sendStatus(t), 'Link copied.');
    assert.strictEqual(t.btn('Copy link').disabled, false);
  }
});

// What stays on screen after the save

test('after a save the screen says where it went and links to OneDrive', async () => {
  const t = await toSend({});
  await t.press('Copy link');
  assert(t.text().includes('Saved to OneDrive › AI Gator Skills › weekly-report.'));
  const link = t.dom.find(t.root(), (el) => el.tag === 'a');
  assert.strictEqual(link.textContent, 'Open in OneDrive');
  assert.strictEqual(link.href, PUBLISHED.web_url);
  assert.strictEqual(link.target, '_blank');
  assert.strictEqual(link.rel, 'noopener');
  assert.strictEqual(t.one('ss-link-text').textContent, PUBLISHED.link);
  assert.strictEqual(msgBox(t).value, PUBLISHED.message);
});

test('Open in OneDrive is only offered for an https link', async () => {
  for (const web_url of ['http://contoso.sharepoint.com/x', 'javascript:alert(1)', '', undefined]) {
    const t = await toSend({ post: publishWith({ web_url }) });
    await t.press('Copy link');
    assert.strictEqual(
      t.dom.find(t.root(), (el) => el.tag === 'a'),
      null,
      String(web_url),
    );
  }
});

test('the saved line falls back to the chosen folder, or the locked one, when the server gives no path', async () => {
  const a = await toSend({ post: publishWith({ saved_path: undefined, folder: undefined }) });
  await a.press('Copy link');
  assert(a.text().includes('Saved to OneDrive › AI Gator Skills.'));
  const b = await toSend({
    get: lockedLocations,
    post: publishWith({ saved_path: [], folder: undefined }),
  });
  await b.press('Copy link');
  assert(b.text().includes('Saved to Contoso Team › Documents › Team Skills.'));
});

test('after a save, Back shows that folder as fixed and sends no root next time', async () => {
  const t = await toSend({ pick: 1 });
  await t.press('Copy link');
  assert.deepStrictEqual(t.calls.post[0].payload.root, { drive_id: 'b!team', folder_id: 'f1' });
  await t.press('Back');
  assert.strictEqual(t.cls('ss-label')[0].textContent, 'Saved in');
  assert.strictEqual(t.radios().length, 0);
  await t.press('Next');
  await t.press('Copy link');
  assert.strictEqual(t.calls.post.filter((p) => p.url === PUBLISH_ROUTE)[1].payload.root, null);
});

test('a skill saved to a new folder because the old one was deleted says so', async () => {
  const d = await toSend({ post: publishWith({ relinked: true }) });
  await d.press('Copy link');
  assert.deepStrictEqual(noticeTitles(d), ['Saved to a new folder']);
  assert(d.text().includes('The earlier link does not work anymore.'));
  const plain = await toSend({ post: publishWith({ relinked: false }) });
  await plain.press('Copy link');
  assert.deepStrictEqual(noticeTitles(plain), []);
});

test('people the folder would not accept are listed in a notice, singular and plural', async () => {
  const one = await toSend({ post: publishWith({ ungranted: ['x@gmail.com'] }) });
  await one.press('Copy link');
  assert.deepStrictEqual(noticeTitles(one), ['Access was not granted for x@gmail.com']);
  assert(
    one
      .text()
      .includes(
        'OneDrive would not let this person open the skill, usually because they are outside your organization. Add them in OneDrive',
      ),
  );
  const many = await toSend({ post: publishWith({ ungranted: ['x@gmail.com', 'y@yahoo.com'] }) });
  await many.press('Copy link');
  assert.deepStrictEqual(noticeTitles(many), [
    'Access was not granted for x@gmail.com, y@yahoo.com',
  ]);
  assert(many.text().includes('OneDrive would not let these people open the skill'));
  assert(
    many
      .text()
      .includes(
        'Add each of them in OneDrive (Open in OneDrive, then Share) so the link works for them.',
      ),
  );
  const none = await toSend({});
  await none.press('Copy link');
  assert.deepStrictEqual(noticeTitles(none), []);
});

// Closing while something is running

test('closing while the save is running still refreshes once it succeeds, and sends nothing', async () => {
  const g = gated([PUBLISH_ROUTE]);
  const t = await toSend({ post: g });
  sendBtn(t).click();
  await flush();
  t.btn('×').click();
  assert.strictEqual(t.root(), null);
  assert.strictEqual(t.calls.refresh, 0);
  g.pending[PUBLISH_ROUTE][0].resolve(json(clone(PUBLISHED)));
  await flush();
  assert.strictEqual(t.calls.refresh, 1);
  assert.deepStrictEqual(t.calls.order, ['publish']);
  assert.deepStrictEqual(t.calls.toasts, []);
});

test('closing while the save is running does not refresh when it fails', async () => {
  const g = gated([PUBLISH_ROUTE]);
  const t = await toSend({ post: g });
  t.btn('Copy link').click();
  await flush();
  t.dom.key('Escape');
  g.pending[PUBLISH_ROUTE][0].resolve(fail(500, 'boom', 'Nope'));
  await flush();
  assert.strictEqual(t.calls.refresh, 0);
  assert.deepStrictEqual(t.clip.written, []);
});

test('closing while the draft is being prepared refreshes once and approves nothing', async () => {
  const g = gated([DRAFT_ROUTE]);
  const t = await toSend({ post: g });
  sendBtn(t).click();
  await flush();
  assert.strictEqual(sendStatus(t), 'Preparing the email...');
  t.btn('×').click();
  assert.strictEqual(t.calls.refresh, 1);
  g.pending[DRAFT_ROUTE][0].resolve(json(clone(DRAFT)));
  await flush();
  assert.strictEqual(t.calls.refresh, 1);
  assert.deepStrictEqual(t.calls.order, ['publish', 'draft']);
  assert.deepStrictEqual(t.calls.toasts, []);
});

test('the list refreshes on close only when the skill was saved, and only once', async () => {
  const a = await open({});
  a.btn('×').click();
  assert.strictEqual(a.calls.refresh, 0);

  const b = await toSend({});
  b.btn('×').click();
  assert.strictEqual(b.calls.refresh, 0);

  const c = await toSend({});
  await c.press('Copy link');
  assert.strictEqual(c.calls.refresh, 0);
  c.dom.key('Escape');
  c.shell.close();
  assert.strictEqual(c.calls.refresh, 1);

  const d = await toSend({});
  await d.press(SEND);
  assert.strictEqual(d.calls.refresh, 1, 'a send closes the modal, which refreshes once');
});

// Keyboard and focus

test('Escape closes the screen and puts the focus back where it came from', async () => {
  const t = boot({ search: makeSearch() });
  const trigger = t.dom.document.createElement('button');
  t.dom.state.activeElement = trigger;
  t.start();
  await flush();
  await t.press('Next');
  enter(t, 'bob@contoso.com');
  assert.notStrictEqual(t.dom.state.activeElement, trigger);
  const e = t.dom.key('Escape');
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(t.root(), null);
  assert.strictEqual(t.dom.state.activeElement, trigger);
  assert.deepStrictEqual(t.calls.post, []);
});

test('Tab wraps from the send button to Close and Shift+Tab wraps back', async () => {
  const t = await toSend({});
  sendBtn(t).focus();
  let e = t.dom.key('Tab');
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(t.dom.state.activeElement, t.btn('×'));
  e = t.dom.key('Tab', true);
  assert.strictEqual(e.prevented, true);
  assert.strictEqual(t.dom.state.activeElement, sendBtn(t));
  t.btn('Back').focus();
  assert.strictEqual(t.dom.key('Tab').prevented, false);
  assert.strictEqual(t.dom.key('Tab', true).prevented, false);
});

test('with the send off, Back is the last stop of the Tab loop', async () => {
  const t = await toSend({ get: lockedLocations }, []);
  assert.strictEqual(sendBtn(t).disabled, true);
  t.btn('Back').focus();
  assert.strictEqual(t.dom.key('Tab').prevented, true);
  assert.strictEqual(t.dom.state.activeElement, t.btn('×'));
});

test('the focus returns to the send button after a failed send', async () => {
  const t = await toSend({ post: failOn(DRAFT_ROUTE, 502, 'mail_down', 'x') });
  await t.press(SEND);
  assert.strictEqual(t.dom.state.activeElement, sendBtn(t));
});

test('the stop moves the focus to its first choice', async () => {
  const t = await toSend({ post: publishWith({ ungranted: ['x@gmail.com'] }) }, [
    'ann',
    'x@gmail.com',
  ]);
  await t.press(SEND);
  assert.strictEqual(t.dom.state.activeElement, t.btn('Remove x@gmail.com and continue'));
  assert.strictEqual(t.dom.key('Tab').prevented, false);
});

test('opening a second share modal replaces the first', async () => {
  const t = await toSend({});
  await t.press('Copy link');
  const first = t.shell;
  t.start();
  assert.strictEqual(t.dom.document.body.children.length, 1);
  assert.strictEqual(first.closed, true);
  assert.notStrictEqual(t.shell, first);
  assert.strictEqual(t.calls.refresh, 1);
});

test('the modal never writes markup: names, ids and messages stay literal text', async () => {
  const evil = { name: '<img src=x onerror=1>', email: 'evil@contoso.com' };
  const message = 'Open <b>this</b> <img src=x>';
  const t = await toSend(
    {
      skill: '<b>x</b>',
      search: makeSearch(() => Promise.resolve([evil])),
      get: (url) =>
        url.startsWith(PREVIEW_ROUTE)
          ? json({ title: '<u>T</u>', message: '<s>m</s>' })
          : undefined,
      post: publishWith({ message, saved_path: ['<i>One</i>'] }),
    },
    ['ann'],
  );
  assert.strictEqual(t.heading(), 'Share "<b>x</b>"');
  assert.deepStrictEqual(
    t.cls('ss-to-row').map((r) => r.textContent),
    ['<img src=x onerror=1> evil@contoso.com' + 'Can view'],
  );
  assert.strictEqual(msgBox(t).value, '<s>m</s>');
  assert.strictEqual(noteBox(t).value, "Hi, I'm sharing the skill <u>T</u> with you.");
  await t.press('Copy link');
  assert.strictEqual(msgBox(t).value, message);
  assert(t.text().includes('Saved to <i>One</i>.'));
  const markup = t.dom.find(t.root(), (el) => ['b', 'i', 'img', 'u', 's'].indexOf(el.tag) !== -1);
  assert.strictEqual(markup, null);
});

// ── extractLink ──────────────────────────────────────────────────────────

const LINK = 'aigator://share?d=eyJkIjoiYWJjIiwiZiI6MX0';

test('extractLink returns a plain link unchanged', () => {
  assert.strictEqual(pure.extractLink(LINK), LINK);
  assert.strictEqual(pure.extractLink('  ' + LINK + '\n'), LINK);
});

test('extractLink finds the link inside a sentence and drops trailing punctuation', () => {
  assert.strictEqual(pure.extractLink('Hi! Open ' + LINK + '. Thanks'), LINK);
  assert.strictEqual(pure.extractLink('(' + LINK + '),'), LINK);
  assert.strictEqual(pure.extractLink('<' + LINK + '>'), LINK);
});

test('extractLink finds links in the ai-gator-skill://<service>/ shape', () => {
  const GH = 'ai-gator-skill://github/eyJ2IjoxLCJvd25lciI6Im1lIn0';
  assert.strictEqual(pure.extractLink(GH), GH);
  assert.strictEqual(pure.extractLink('Open ' + GH + '. Thanks'), GH);
  assert.strictEqual(pure.extractLink('<' + GH + '>,'), GH);
  assert.strictEqual(pure.extractLink('ai-gator-skill://github/'), '');
  assert.strictEqual(pure.extractLink('ai-gator-skill://eyJ2IjoxfQ'), '');
});

test('extractLink returns the first link and empty when there is none', () => {
  assert.strictEqual(pure.extractLink(LINK + ' and aigator://share?d=other'), LINK);
  assert.strictEqual(pure.extractLink('https://example.com/x'), '');
  assert.strictEqual(pure.extractLink('aigator://share?d='), '');
  assert.strictEqual(pure.extractLink(''), '');
  assert.strictEqual(pure.extractLink(undefined), '');
});

// ── openLinkReview ───────────────────────────────────────────────────────

const REVIEW = {
  skill_id: 'weekly-report',
  title: 'Weekly Report',
  description: 'Drafts the weekly status report.',
  author: 'Ann Lee',
  version: 2,
  latest: 2,
  created_at: '2026-11-01T10:00:00Z',
  digest: 'sha256:deadbeef',
  has_scripts: false,
  requested_tools: {},
  summary: { lines: ['Reads your calendar'], digest: 'sha256:deadbeef' },
  collision: '',
};

function reviewDeps(dom, review, installResult, extra) {
  const calls = { post: [], alerts: [], refresh: 0, installed: [], reviews: [], permission: [] };
  const deps = Object.assign(
    {
      postJson: async (url, payload) => {
        calls.post.push({ url, payload: JSON.parse(JSON.stringify(payload)) });
        if (url === '/api/skills/share/review') return review;
        return (
          installResult || { resp: { ok: true }, body: { ok: true, skill_id: 'weekly-report' } }
        );
      },
      showAlert: (msg, kind) => calls.alerts.push({ msg, kind }),
      errorMessage: (body) => (body && body.detail && body.detail.message) || 'Unknown error',
      appendPermissionList: (container, summary) => {
        calls.permission.push(summary);
        const p = dom.document.createElement('p');
        p.textContent = 'PERM:' + summary.lines.join('|');
        container.appendChild(p);
      },
      onInstalled: (r, rev) => {
        calls.installed.push(r);
        calls.reviews.push(rev);
      },
      refresh: () => {
        calls.refresh += 1;
      },
    },
    extra,
  );
  return { deps, calls };
}

const okReview = (over) => ({ resp: { ok: true }, body: Object.assign({}, REVIEW, over) });

test('module exposes openLinkReview and extractLink', () => {
  const api = load(makeDom());
  assert.strictEqual(typeof api.openLinkReview, 'function');
  assert.strictEqual(typeof api.extractLink, 'function');
});

test('review modal shows title, description, author, scripts no, permissions and the nothing-installed note', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(dom, okReview());
  await api.openLinkReview(LINK, deps);

  assert.deepStrictEqual(calls.post, [
    { url: '/api/skills/share/review', payload: { link: LINK } },
  ]);
  const modal = dom.byClass(dom.document.body.children[0], 'mp-modal');
  assert.strictEqual(modal.getAttribute('role'), 'dialog');
  const title = dom.byClass(modal, 'mp-modal-title');
  assert.strictEqual(title.textContent, 'Review "Weekly Report"');
  assert.strictEqual(modal.getAttribute('aria-labelledby'), title.id);
  assert(dom.byText(modal, 'Drafts the weekly status report.'));
  assert(dom.byText(modal, 'Shared by Ann Lee, version 2'));
  assert.strictEqual(dom.byText(modal, 'Newer version 2 is available'), null);
  const scripts = dom.byText(modal, 'Contains scripts: no');
  assert(scripts);
  assert(!scripts.className.includes('mp-modal-community-warn'));
  assert(dom.byText(modal, 'PERM:Reads your calendar'));
  assert.deepStrictEqual(calls.permission, [REVIEW.summary]);
  assert(dom.byText(modal, 'Nothing is installed until you choose Install.'));
  assert.strictEqual(dom.byText(modal, 'Install').disabled, false);
  assert(dom.byText(modal, 'Cancel'));
});

test('scripts yes is emphasised and a newer version is announced', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps } = reviewDeps(dom, okReview({ has_scripts: true, version: 1, latest: 3 }));
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];

  const scripts = dom.byText(modal, 'Contains scripts: yes');
  assert(scripts.className.split(' ').includes('mp-modal-community-warn'));
  assert(dom.byText(modal, 'Newer version 3 is available. Ask Ann Lee for the latest link.'));
});

test('Details toggle reveals the fingerprint', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps } = reviewDeps(dom, okReview());
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];

  const fp = dom.byText(modal, 'Fingerprint: sha256:deadbeef');
  assert.strictEqual(fp.hidden, true);
  const toggle = dom.byText(modal, 'Details');
  assert.strictEqual(toggle.getAttribute('aria-expanded'), 'false');
  toggle.click();
  assert.strictEqual(fp.hidden, false);
  assert.strictEqual(toggle.getAttribute('aria-expanded'), 'true');
  toggle.click();
  assert.strictEqual(fp.hidden, true);
});

test('each collision shows its sentence and disables Install', async () => {
  const texts = {
    mine: 'You already have a skill of your own with this name. Rename or remove it to install this one.',
    installed: 'A skill with this name is already installed. Remove it to install this one.',
    native: 'This name is used by a built-in skill.',
  };
  for (const key of Object.keys(texts)) {
    const dom = makeDom();
    const api = load(dom);
    const { deps, calls } = reviewDeps(dom, okReview({ collision: key }));
    await api.openLinkReview(LINK, deps);
    const modal = dom.document.body.children[0];
    assert(dom.byText(modal, texts[key]), key);
    const install = dom.byText(modal, 'Install');
    assert.strictEqual(install.disabled, true, key);
    install.click();
    await flush();
    assert.strictEqual(calls.post.length, 1, 'a disabled Install posts nothing: ' + key);
  }
});

test('Install posts exactly link, version and digest from the review response', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(dom, okReview({ version: 2, latest: 4 }));
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];

  dom.byText(modal, 'Install').click();
  await flush();

  assert.strictEqual(calls.post.length, 2);
  assert.strictEqual(calls.post[1].url, '/api/skills/share/install');
  assert.deepStrictEqual(calls.post[1].payload, {
    link: LINK,
    version: 2,
    digest: 'sha256:deadbeef',
  });
  assert.deepStrictEqual(calls.alerts, [], 'onInstalled owns the outcome message');
  assert.deepStrictEqual(calls.installed, [{ ok: true, skill_id: 'weekly-report' }]);
  assert.strictEqual(calls.reviews[0].title, 'Weekly Report', 'onInstalled also gets the review');
  assert.strictEqual(calls.refresh, 1);
  assert.strictEqual(dom.document.body.children.length, 0);
});

test('a failed review opens no modal and reports the error', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(dom, {
    resp: { ok: false, status: 400 },
    body: { detail: { error: 'invalid_link', message: 'That is not a valid share link.' } },
  });
  const out = await api.openLinkReview(LINK, deps);

  assert.strictEqual(out, null);
  assert.strictEqual(dom.document.body.children.length, 0);
  assert.deepStrictEqual(calls.alerts, [{ msg: 'That is not a valid share link.', kind: 'error' }]);
});

test('a review that throws opens no modal and reports the error', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(dom, null, null, {
    postJson: async () => {
      throw new Error('offline');
    },
  });
  await api.openLinkReview(LINK, deps);
  assert.strictEqual(dom.document.body.children.length, 0);
  assert.strictEqual(calls.alerts.length, 1);
  assert.strictEqual(calls.alerts[0].kind, 'error');
});

test('a failed install keeps the modal open with the message and re-enables Install', async () => {
  const dom = makeDom();
  const api = load(dom);
  const message = 'The package changed since you reviewed it. Review it again before installing.';
  const { deps, calls } = reviewDeps(dom, okReview(), {
    resp: { ok: false, status: 409 },
    body: { detail: { error: 'content_changed', message } },
  });
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];
  const install = dom.byText(modal, 'Install');
  install.click();
  assert.strictEqual(install.disabled, true, 'disabled while installing');
  await flush();

  assert.strictEqual(dom.document.body.children.length, 1);
  assert.strictEqual(dom.byClass(modal, 'ss-error').textContent, message);
  assert.strictEqual(install.disabled, false);
  assert.strictEqual(calls.installed.length, 0);
  assert.strictEqual(calls.refresh, 0);
  assert.strictEqual(calls.alerts.length, 0);
});

test('Cancel and Escape post nothing beyond the review', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(dom, okReview());
  await api.openLinkReview(LINK, deps);
  dom.byText(dom.document.body.children[0], 'Cancel').click();
  assert.strictEqual(dom.document.body.children.length, 0);

  await api.openLinkReview(LINK, deps);
  dom.key('Escape');
  assert.strictEqual(dom.document.body.children.length, 0);
  assert.deepStrictEqual(
    calls.post.map((c) => c.url),
    ['/api/skills/share/review', '/api/skills/share/review'],
  );
  assert.strictEqual(calls.installed.length + calls.refresh, 0);
});

test('server text in the review modal is set with textContent only', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps } = reviewDeps(
    dom,
    okReview({ title: '<img src=x onerror=alert(1)>', author: '<b>x</b>' }),
  );
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];
  assert.strictEqual(
    dom.byClass(modal, 'mp-modal-title').textContent,
    'Review "<img src=x onerror=alert(1)>"',
  );
  assert(dom.byText(modal, 'Shared by <b>x</b>, version 2'));
});

test('a newer version of an installed shared skill reads "Update v1 to v2" and installs on Update', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(
    dom,
    okReview({ installed_version: 1, version: 2, latest: 2, up_to_date: false }),
  );
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];

  assert(dom.byText(modal, 'Update v1 to v2'));
  assert(dom.byText(modal, 'Nothing changes until you choose Update.'));
  assert.strictEqual(dom.byText(modal, 'Nothing is installed until you choose Install.'), null);
  assert.strictEqual(dom.byText(modal, 'Install'), null);
  assert(dom.byText(modal, 'Cancel'));

  dom.byText(modal, 'Update').click();
  await flush();
  const install = calls.post.find((c) => c.url === '/api/skills/share/install');
  assert(install, 'the Update button posts to the install route');
  assert.strictEqual(install.payload.digest, 'sha256:deadbeef');
  assert.strictEqual(calls.installed.length, 1);
});

test('an up-to-date shared skill has no Install or Update button, only Close', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps, calls } = reviewDeps(
    dom,
    okReview({ installed_version: 2, version: 2, latest: 2, up_to_date: true }),
  );
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];

  assert(dom.byText(modal, 'Already up to date (v2).'));
  assert.strictEqual(dom.byText(modal, 'Install'), null);
  assert.strictEqual(dom.byText(modal, 'Update'), null);
  assert.strictEqual(dom.byText(modal, 'Cancel'), null);
  dom.byTag(dom.byClass(modal, 'mp-modal-actions'), 'button').click();
  assert.strictEqual(dom.document.body.children.length, 0);
  assert.deepStrictEqual(
    calls.post.map((c) => c.url),
    ['/api/skills/share/review'],
  );
});

test('a same-name skill from somewhere else is still a blocking collision, not an update', async () => {
  const dom = makeDom();
  const api = load(dom);
  const { deps } = reviewDeps(
    dom,
    okReview({ collision: 'installed', installed_version: null, up_to_date: false }),
  );
  await api.openLinkReview(LINK, deps);
  const modal = dom.document.body.children[0];
  assert.strictEqual(dom.byText(modal, 'Install').disabled, true);
  assert.strictEqual(dom.byText(modal, 'Update'), null);
});
