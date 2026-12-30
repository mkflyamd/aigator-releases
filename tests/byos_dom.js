// Runs byos.js against the fake DOM for the model settings tests.
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { Node, makeDoc } = require('./fake_dom');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'byos.js'), 'utf8');
const flush = () => new Promise((resolve) => setImmediate(resolve));

Node.prototype.appendChild = function (node) {
  this.append(node);
  return node;
};
Node.prototype.replaceChildren = function (...nodes) {
  this.children = [];
  this.append(...nodes);
};

// `server` may be changed by a test between steps; `tick` runs the timers the page set.
async function load({ profiles = [], copilot = null, signIn, storage = {} } = {}) {
  const server = {
    profiles,
    copilot,
    attempt: { state: 'waiting' },
    install: { state: 'installing' },
  };
  const timers = [];
  const opened = [];
  let reloads = 0;
  const doc = makeDoc();
  const byId = (node, id) =>
    node.id === id ? node : node.children.reduce((found, c) => found || byId(c, id), null);
  doc.getElementById = (id) => byId(doc.body, id);
  const host = (id) => {
    const node = doc.createElement('div');
    node.id = id;
    doc.body.append(node);
    return node;
  };
  const rows = host('byos-model-rows');
  const add = host('llm-add-profile-btn');
  const posts = [];
  const forms = [];
  const keys = [];
  const window = {
    innerWidth: 1200,
    loadLlmProfiles: async () => {
      reloads += 1;
    },
    open: (url) => opened.push(url),
    addEventListener(type, fn) {
      if (type === 'keydown') keys.push(fn);
    },
  };
  vm.runInNewContext(source, {
    document: doc,
    window,
    showLlmProfileForm: () => forms.push('create'),
    localStorage: {
      getItem: (key) => storage[key] ?? null,
      setItem: (key, value) => {
        storage[key] = value;
      },
    },
    setTimeout: (fn) => timers.push(fn),
    clearTimeout() {},
    fetch: async (url, options) => {
      if (options && options.method === 'POST') {
        posts.push(url);
        return signIn || { ok: true, status: 200, json: async () => ({ attempt_id: 'a1' }) };
      }
      const body = url.includes('/sign-in/')
        ? server.attempt
        : url.includes('/install/')
          ? server.install
          : { profiles: server.profiles, copilot: server.copilot };
      return { ok: true, status: 200, json: async () => body };
    },
  });
  await window.byosRefresh();
  const press = (key, shiftKey = false) => {
    const event = { key, shiftKey, preventDefault() {}, stopPropagation() {} };
    keys.forEach((fn) => fn(event));
  };
  const tick = async () => {
    timers.splice(0).forEach((fn) => fn());
    await flush();
  };
  return {
    doc,
    rows,
    add,
    posts,
    forms,
    press,
    window,
    server,
    tick,
    opened,
    reloads: () => reloads,
  };
}

const buttonNamed = (root, text) =>
  root.querySelectorAll('button').find((b) => b.textContent === text);

const planButton = (root, title) =>
  root.querySelectorAll('button.byos-plan').find((b) => b.querySelector('b').textContent === title);

module.exports = { load, flush, buttonNamed, planButton };
