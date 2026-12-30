// Usage sharing: first-run notice (the reporting gate), Settings opt-out and delivery status.
(function () {
  'use strict';

  var NOTICE_TITLE = 'AI Gator collects usage analytics';
  var NOTICE_INTRO =
    'To understand how AI Gator is used and improve it, it collects usage analytics.';
  var STATUS_TEXT = {
    waiting: 'Waiting. The first report has not been sent yet.',
    delayed: "Delayed. Couldn't send, trying again.",
    signin: 'Sign-in needed. Sign in with your work account to send reports.',
    sent: 'Sent.',
    paused: 'Off. Nothing is being reported.',
  };

  var current = null;
  var noticeHost = null;
  var noticeOpener = null;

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

  async function request(method, path, body) {
    var opts = { method: method };
    if (body) {
      opts.headers = { 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(body);
    }
    var r = await fetch('/api/usage-sharing' + path, opts);
    if (!r.ok) throw new Error('status ' + r.status);
    return r.json();
  }

  function fetchStatus() {
    return request('GET', '');
  }

  function statusLine(status) {
    var text = STATUS_TEXT[status.status] || '';
    if (status.last_sent_at) {
      var when = new Date(status.last_sent_at);
      if (!isNaN(when)) text += ' Last report ' + when.toLocaleString() + '.';
    }
    return text;
  }

  function render(status) {
    current = status;
    var section = document.getElementById('usage-sharing-section');
    if (!section) return;
    section.hidden = !status.available;
    var line = document.getElementById('usage-sharing-status');
    if (line) line.textContent = statusLine(status);
    var toggle = document.getElementById('usage-sharing-toggle');
    if (toggle) toggle.checked = status.enabled !== false;
  }

  async function refresh() {
    try {
      render(await fetchStatus());
    } catch (_) {}
  }

  function setInert(host, value) {
    Array.prototype.forEach.call(document.body.children, function (child) {
      if (child !== host && child.tagName !== 'SCRIPT') child.inert = value;
    });
  }

  function closeNotice(restoreFocus) {
    if (!noticeHost) return;
    setInert(noticeHost, false);
    noticeHost.remove();
    noticeHost = null;
    if (restoreFocus && noticeOpener && document.contains(noticeOpener)) noticeOpener.focus();
  }

  async function acknowledge() {
    try {
      render(await request('POST', '/acknowledge'));
    } catch (_) {
      return;
    }
    closeNotice(true);
  }

  function openNotice() {
    if (noticeHost) return;
    noticeOpener = document.activeElement;

    var titleEl = el('h3', {
      id: 'usage-notice-title',
      class: 'usage-notice-title',
      tabindex: '-1',
      text: NOTICE_TITLE,
    });
    var actions = el('div', { class: 'confirm-modal-actions usage-notice-actions' });
    var okBtn = el('button', {
      type: 'button',
      class: 'btn-primary',
      text: 'OK',
    });
    okBtn.addEventListener('click', acknowledge);
    actions.appendChild(okBtn);

    var box = el(
      'div',
      {
        class: 'confirm-modal-box usage-notice-box',
        role: 'dialog',
        'aria-modal': 'true',
        'aria-labelledby': 'usage-notice-title',
        'aria-describedby': 'usage-notice-intro',
      },
      [
        titleEl,
        el('p', { id: 'usage-notice-intro', class: 'usage-notice-intro', text: NOTICE_INTRO }),
        actions,
      ],
    );
    var host = el('div', { class: 'confirm-modal-overlay usage-notice-overlay' }, [box]);
    noticeHost = host;
    document.body.appendChild(host);
    setInert(host, true);
    titleEl.focus();

    host.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        e.preventDefault();
        closeNotice(true);
        return;
      }
      if (e.key !== 'Tab') return;
      var buttons = Array.prototype.slice.call(host.querySelectorAll('button'));
      var active = document.activeElement;
      if (e.shiftKey && (active === buttons[0] || active === titleEl)) {
        e.preventDefault();
        buttons[buttons.length - 1].focus();
      } else if (!e.shiftKey && active === buttons[buttons.length - 1]) {
        e.preventDefault();
        buttons[0].focus();
      }
    });
  }

  function anotherOverlayOpen() {
    if (document.querySelector('.confirm-modal-overlay')) return true;
    var onboarding = document.getElementById('onboarding-container');
    return !!(onboarding && onboarding.children.length);
  }

  function offerFirstRunNotice(attempt) {
    if (attempt > 180 || !current || !current.available) return;
    if (current.acknowledged || current.enabled === false) return;
    if (anotherOverlayOpen()) {
      setTimeout(function () {
        offerFirstRunNotice(attempt + 1);
      }, 10000);
      return;
    }
    openNotice();
  }

  function wireSettings() {
    var toggle = document.getElementById('usage-sharing-toggle');
    if (toggle) {
      toggle.addEventListener('change', async function () {
        var wanted = toggle.checked;
        toggle.disabled = true;
        try {
          render(await request('PUT', '/enabled', { enabled: wanted }));
          if (wanted && current && !current.acknowledged) openNotice();
        } catch (_) {
          toggle.checked = !wanted;
        }
        toggle.disabled = false;
      });
    }
    var tip = document.getElementById('usage-sharing-tip-wrap');
    if (tip) {
      tip.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') tip.classList.add('dismissed');
      });
      ['mouseleave', 'focusout'].forEach(function (type) {
        tip.addEventListener(type, function () {
          tip.classList.remove('dismissed');
        });
      });
    }
  }

  async function init() {
    wireSettings();
    try {
      render(await fetchStatus());
    } catch (_) {
      return;
    }
    setTimeout(function () {
      offerFirstRunNotice(0);
    }, 3000);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
