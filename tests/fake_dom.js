// A small fake DOM for the Remote control eye tests.
class Node {
  constructor(doc, tag) {
    this.doc = doc;
    this.tagName = tag;
    this.children = [];
    this.parent = null;
    this.attrs = {};
    this.className = '';
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.hidden = false;
    this.offsetWidth = 340;
    this.offsetHeight = 40;
    this._text = '';
  }
  get classList() {
    const node = this;
    return {
      toggle(name, on) {
        const set = new Set(node.className.split(/\s+/).filter(Boolean));
        if (on) set.add(name);
        else set.delete(name);
        node.className = [...set].join(' ');
      },
      add(name) {
        this.toggle(name, true);
      },
      contains: (name) => node.className.split(/\s+/).includes(name),
    };
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v);
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set innerHTML(_html) {
    const svg = new Node(this.doc, 'svg');
    svg.className = 'gator-eye';
    svg.parent = this;
    this.children = [svg];
  }
  get firstChild() {
    return this.children[0];
  }
  set type(v) {
    this.attrs.type = v;
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  getAttribute(k) {
    return k in this.attrs ? this.attrs[k] : null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  append(...nodes) {
    nodes.forEach((n) => {
      const node = typeof n === 'string' ? this.doc.createTextNode(n) : n;
      node.parent = this;
      this.children.push(node);
    });
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  replaceWith(next) {
    const siblings = this.parent.children;
    siblings[siblings.indexOf(this)] = next;
    next.parent = this.parent;
    this.parent = null;
  }
  contains(node) {
    for (let n = node; n; n = n.parent) if (n === this) return true;
    return false;
  }
  get isConnected() {
    return this.doc.body.contains(this);
  }
  focus() {
    this.doc.activeElement = this;
  }
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
  getBoundingClientRect() {
    return { bottom: 30, right: 300 };
  }
  matches(compound) {
    const tag = compound.match(/^[a-z][a-z0-9]*/);
    if (tag && tag[0] !== this.tagName) return false;
    const attrs = [...compound.matchAll(/\[([\w-]+)="([^"]*)"\]/g)];
    if (!attrs.every(([, k, v]) => this.getAttribute(k) === v)) return false;
    const classes = (compound.match(/\.[\w-]+/g) || []).map((c) => c.slice(1));
    const own = this.className.split(/\s+/);
    return classes.every((c) => own.includes(c));
  }
  all(selector) {
    const chains = selector.split(',').map((part) => part.trim().split(/\s+/));
    const found = [];
    const walk = (node, ancestors) => {
      node.children.forEach((child) => {
        if (child.tagName === '#text') return;
        let at = 0;
        const path = ancestors.concat(child);
        const fits = (chain) => {
          at = 0;
          return (
            child.matches(chain[chain.length - 1]) &&
            chain.slice(0, -1).every((part) => {
              while (at < path.length - 1 && !path[at].matches(part)) at += 1;
              at += 1;
              return at <= path.length - 1;
            })
          );
        };
        if (chains.some(fits)) found.push(child);
        walk(child, path);
      });
    };
    walk(this, []);
    return found;
  }
  querySelector(selector) {
    return this.all(selector)[0] || null;
  }
  querySelectorAll(selector) {
    return this.all(selector);
  }
}

function makeDoc() {
  const doc = {
    listeners: {},
    activeElement: null,
    documentElement: { style: { setProperty() {} } },
    createElement: (tag) => new Node(doc, tag),
    querySelector: (selector) => doc.body.querySelector(selector),
    createTextNode(text) {
      const node = new Node(doc, '#text');
      node._text = text;
      return node;
    },
    addEventListener(type, fn) {
      (doc.listeners[type] = doc.listeners[type] || []).push(fn);
    },
  };
  doc.body = new Node(doc, 'body');
  return doc;
}

module.exports = { Node, makeDoc };
