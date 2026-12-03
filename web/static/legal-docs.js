// Legal documents: the in-app document viewer and the About dialog's Legal row.
//
// The five documents ship inside the desktop build (resources/legal) and are read
// through GET /api/legal/<name>. The Terms are accepted on the Windows installer
// page, not in the app, so there is no first-run notice here.
(function () {
  'use strict';

  var DOCS = [
    { name: 'TERMS.md', label: 'Terms of Use' },
    { name: 'PRIVACY.md', label: 'Privacy Policy' },
    { name: 'TRADEMARKS.md', label: 'Trademarks' },
    { name: 'NOTICE', label: 'Notices' },
    { name: 'LICENSE', label: 'License' },
  ];

  function el(tag, props, children) {
    var node = document.createElement(tag);
    Object.keys(props || {}).forEach(function (key) {
      if (key === 'text') node.textContent = props[key];
      else if (key === 'class') node.className = props[key];
      else node.setAttribute(key, props[key]);
    });
    (children || []).forEach(function (child) {
      node.appendChild(child);
    });
    return node;
  }

  function link(props, label, onClick) {
    var a = el('button', { type: 'button', class: 'legal-doc-link', text: label });
    Object.keys(props || {}).forEach(function (key) {
      a.setAttribute(key, props[key]);
    });
    a.addEventListener('click', function (e) {
      e.preventDefault();
      onClick();
    });
    return a;
  }

  // ── Document viewer ────────────────────────────────────────────────────────
  function renderDocBody(target, name, text) {
    target.innerHTML = '';
    // Markdown documents are rendered by the chat renderer, which escapes HTML
    // and strips active elements. NOTICE and LICENSE are plain text.
    if (/\.md$/i.test(name) && typeof window.renderMarkdown === 'function') {
      target.classList.add('legal-doc-markdown');
      target.innerHTML = window.renderMarkdown(text);
      // Defence in depth: the documents are first-party, but strip anything
      // active and refuse script-bearing URL schemes exactly as the chat renderer does.
      target
        .querySelectorAll('script,iframe,object,embed,form,input,button,style,link')
        .forEach(function (node) {
          node.remove();
        });
      target.querySelectorAll('*').forEach(function (node) {
        Array.prototype.slice.call(node.attributes).forEach(function (attr) {
          if (/^on/i.test(attr.name) || /^(javascript|data|vbscript):/i.test(attr.value.trim())) {
            node.removeAttribute(attr.name);
          }
        });
      });
    } else {
      target.classList.remove('legal-doc-markdown');
      var pre = el('pre', { class: 'legal-doc-pre', text: text });
      target.appendChild(pre);
    }
  }

  function openDoc(name) {
    var meta = DOCS.filter(function (d) {
      return d.name === name;
    })[0];
    if (!meta) return;
    var existing = document.getElementById('legal-viewer-overlay');
    if (existing) existing.remove();

    var body = el('div', { class: 'legal-viewer-body', id: 'legal-viewer-body', role: 'document' });
    var titleEl = el('h2', {
      id: 'legal-viewer-title',
      class: 'legal-viewer-title',
      tabindex: '-1',
      text: meta.label,
    });
    var closeBtn = el('button', {
      type: 'button',
      class: 'btn-primary',
      text: 'Close',
      'aria-label': 'Close ' + meta.label,
    });
    var box = el(
      'div',
      {
        class: 'legal-viewer-box',
        role: 'dialog',
        'aria-modal': 'true',
        'aria-labelledby': 'legal-viewer-title',
      },
      [titleEl, body, el('div', { class: 'confirm-modal-actions' }, [closeBtn])],
    );
    var host = el('div', { class: 'confirm-modal-overlay legal-viewer-overlay' }, [box]);
    host.id = 'legal-viewer-overlay';
    document.body.appendChild(host);

    var opener = document.activeElement;
    function close() {
      host.remove();
      if (opener && document.contains(opener)) opener.focus();
    }
    closeBtn.addEventListener('click', close);
    host.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        e.preventDefault();
        close();
        return;
      }
      if (e.key !== 'Tab') return;
      var buttons = Array.prototype.slice.call(host.querySelectorAll('button'));
      if (!buttons.length) return;
      var active = document.activeElement;
      if (e.shiftKey && (active === buttons[0] || active === titleEl)) {
        e.preventDefault();
        buttons[buttons.length - 1].focus();
      } else if (!e.shiftKey && active === buttons[buttons.length - 1]) {
        e.preventDefault();
        buttons[0].focus();
      }
    });

    body.textContent = 'Loading…';
    closeBtn.focus();
    fetch('/api/legal/' + encodeURIComponent(name))
      .then(function (r) {
        if (!r.ok) throw new Error('status ' + r.status);
        return r.text();
      })
      .then(function (text) {
        renderDocBody(body, name, text);
        body.scrollTop = 0;
      })
      .catch(function () {
        body.textContent = 'This document could not be opened.';
      });
  }

  // ── About dialog and Settings Legal links ──────────────────────────────────
  function fillLegalLinks(row, compact) {
    if (!row || row.getAttribute('data-wired') === '1') return;
    row.setAttribute('data-wired', '1');
    if (compact) row.classList.add('about-legal-row');
    DOCS.forEach(function (doc) {
      var b = link(
        { 'data-legal-doc': doc.name, 'aria-label': 'Open ' + doc.label },
        doc.label,
        function () {
          openDoc(doc.name);
        },
      );
      row.appendChild(b);
    });
  }

  function wireAboutLegal() {
    fillLegalLinks(document.getElementById('about-legal-links'));
    fillLegalLinks(document.getElementById('settings-legal-links'), true);
  }

  function init() {
    wireAboutLegal();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();

  // Exposed for the About dialog and tests.
  window.GatorLegal = { openDoc: openDoc, DOCS: DOCS };
})();
