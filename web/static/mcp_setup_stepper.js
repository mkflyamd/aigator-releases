// One stepping dialog that finishes whatever setup a connection needs, for both entry points (the manual Connect
// flow and a skill/plugin install). It renders the backend's `setup` list and runs each step's one action. The front
// end never computes a step or a state: everything shown comes from the row's `setup` (marketplace/mcp_service
// .setup_steps). When a row has no `setup` (an older backend), the caller falls back to the existing review dialog.
//
// Steps, in the backend's order: review -> [host] -> [secrets] -> [prepare] -> start. A step the server does not need
// is not in the list, so a server with nothing to prepare simply has no prepare step.
(function () {
  'use strict';

  var STEP_LABELS = {
    review: 'Review access',
    host: 'Allow on this computer',
    secrets: 'Secrets',
    prepare: 'Prepare packages',
    start: 'Start the server',
  };
  var STEP_TITLES = {
    review: 'Review access',
    host: 'Allow on this computer',
    secrets: 'Secrets',
    prepare: 'Prepare packages',
    start: 'Start the server',
  };
  // The one primary button per step, named for the action the user takes (mirrors the approved mock).
  var STEP_ACTIONS = {
    review: 'Continue',
    host: 'Allow',
    secrets: 'Continue',
    prepare: 'Prepare',
    start: 'Start',
  };

  function $el(tag, attrs, children) {
    var el = document.createElement(tag);
    if (attrs) {
      for (var k in attrs) {
        if (k === 'class' || k === 'className') el.className = attrs[k];
        else if (k === 'text' || k === 'textContent') el.textContent = attrs[k];
        else if (k === 'onclick' && typeof attrs[k] === 'function') el.onclick = attrs[k];
        else if (attrs[k] === true) el.setAttribute(k, '');
        else if (attrs[k] !== false && attrs[k] != null) el.setAttribute(k, attrs[k]);
      }
    }
    if (children) {
      (Array.isArray(children) ? children : [children]).forEach(function (c) {
        if (c == null) return;
        el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
      });
    }
    return el;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function label(step) {
    return STEP_LABELS[step.key] || step.key;
  }

  // The index of the step the user acts on: the backend marks exactly one "current". If a row is momentarily all
  // done or failed, fall back to the first not-done step, else the last.
  function currentIndex(steps) {
    var i = steps.findIndex(function (s) { return s.state === 'current'; });
    if (i !== -1) return i;
    i = steps.findIndex(function (s) { return s.state !== 'done'; });
    return i !== -1 ? i : steps.length - 1;
  }

  function openMcpSetupStepper(conn, opts) {
    opts = opts || {};
    var steps = Array.isArray(conn.setup) ? conn.setup : [];
    var running = null; // {key} while that step's action is in flight
    var err = null;     // {key, detail} when that step's action failed
    var root = document.getElementById('mcp-modal-root');
    if (!root) return { close: function () {} };

    var overlay = $el('div', { class: 'mcp-modal-overlay', role: 'presentation' });
    var modal = $el('div', {
      class: 'mcp-modal',
      role: 'dialog',
      'aria-modal': 'true',
      'aria-label': 'Finish setting up ' + (conn.name || conn.id),
    });
    overlay.appendChild(modal);
    root.appendChild(overlay);

    var header = $el('div', { className: 'mcp-modal-header' });
    var backBtn = $el('button', { class: 'mcp-modal-back', type: 'button', 'aria-label': 'Back', textContent: '‹' });
    backBtn.style.visibility = 'hidden';
    var title = $el('span', { className: 'mcp-modal-title', textContent: opts.title || conn.name || 'Set up server' });
    var closeBtn = $el('button', { className: 'mcp-modal-close', type: 'button', 'aria-label': 'Close', textContent: '×' });
    header.appendChild(backBtn);
    header.appendChild(title);
    header.appendChild(closeBtn);

    var scopeLine = opts.scope
      ? $el('div', { className: 'mcp-scope', textContent: opts.scope })
      : null;

    var strip = $el('div', { className: 'mcp-steps' });
    var body = $el('div', { className: 'mcp-modal-body' });
    var footer = $el('div', { className: 'mcp-modal-footer' });

    modal.appendChild(header);
    if (scopeLine) modal.appendChild(scopeLine);
    modal.appendChild(strip);
    modal.appendChild(body);
    modal.appendChild(footer);

    var handle = { close: close };
    var finished = false; // set once the dialog ends, so onDone/onClose never both fire

    // Raw teardown — no callbacks. Used internally and by handle.close() (a programmatic close must not advance a
    // caller's queue as if the user dismissed it).
    function close() {
      document.removeEventListener('keydown', onKey, true);
      if (overlay && overlay.parentNode) overlay.parentNode.removeChild(overlay);
      overlay = null;
    }

    // Escape leaves only this dialog. Capture phase + stopPropagation keeps it from reaching the Settings drawer's
    // document-level Escape handler, which would close the drawer behind the dialog too.
    function onKey(e) {
      if (e.key !== 'Escape') return;
      e.stopPropagation();
      if (e.preventDefault) e.preventDefault();
      dismiss();
    }
    document.addEventListener('keydown', onKey, true);

    // The user cleared every step: close and report completion exactly once.
    function finish() {
      if (finished) return;
      finished = true;
      close();
      if (typeof opts.onDone === 'function') opts.onDone(conn);
    }

    // The user left before finishing (Cancel or ×): close and tell the caller, so an install queue can move on to
    // the next server rather than stranding the rest. Report it once.
    function dismiss() {
      close();
      if (finished) return;
      finished = true;
      if (typeof opts.onClose === 'function') opts.onClose(conn);
    }
    closeBtn.onclick = dismiss;

    function render() {
      if (!overlay) return;
      clear(strip);
      clear(body);
      clear(footer);
      if (!steps.length) {
        body.appendChild($el('p', { className: 'mcp-step-text', textContent: 'This server is ready.' }));
        return;
      }
      var cur = currentIndex(steps);

      // The guided strip, per the approved mock: a quiet chain of numbered dots joined by connector lines, the ones
      // done in accent, the current one filled, a failed/blocked one in the error colour. The step name is the body
      // heading, so it is not repeated here — each dot keeps its name + state as screen-reader text for anyone who
      // cannot see the shape. The caption at the right says where the user is: "Step 2 of 4". No percent, no timer.
      var chain = $el('ol', { class: 'mcp-dots', 'aria-label': 'Setup steps' });
      steps.forEach(function (s, i) {
        if (i) chain.appendChild($el('li', { class: 'mcp-step-ln', 'aria-hidden': 'true' }));
        var off = s.state === 'failed' || s.state === 'blocked';
        var dotCls = 'mcp-step-dot';
        if (s.state === 'done') dotCls += ' done';
        else if (s.state === 'current') dotCls += ' cur';
        else if (off) dotCls += ' off';
        var stateWord = s.state === 'done' ? 'done'
          : s.state === 'current' ? 'current step'
          : off ? 'off' : 'pending';
        var dot = $el('li', { class: dotCls, 'aria-label': label(s) + ' — ' + stateWord,
          textContent: s.state === 'done' ? '✓' : String(i + 1) });
        dot.setAttribute('title', label(s));
        chain.appendChild(dot);
      });
      strip.appendChild(chain);
      strip.appendChild($el('span', { class: 'mcp-stepcap', textContent: 'Step ' + (cur + 1) + ' of ' + steps.length }));

      // Everything is done: the mock's final screen — a Connected state (with the tool count when the row has one) and
      // a single Done button that closes and reports completion. No live Start button, because nothing is left to do.
      if (steps.every(function (s) { return s.state === 'done'; })) {
        body.appendChild($el('h3', { className: 'mcp-step-title', textContent: 'Connected' }));
        var tools = Number(conn.tool_count) || 0;
        body.appendChild($el('p', { className: 'mcp-step-text',
          textContent: tools > 0 ? 'Ready to use, with ' + tools + ' tool' + (tools === 1 ? '' : 's') + '.'
            : 'This server is ready to use.' }));
        body.appendChild($el('p', { className: 'mcp-step-text', textContent: 'Type / in chat to use them.' }));
        var doneBtn = $el('button', { class: 'btn-primary', type: 'button', textContent: 'Done' });
        doneBtn.onclick = finish;
        footer.appendChild($el('span', { class: 'grow' }));
        footer.appendChild(doneBtn);
        return;
      }

      var step = steps[cur];
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: STEP_TITLES[step.key] || label(step) }));
      body.appendChild($el('p', { className: 'mcp-step-text', textContent: stepText(step) }));

      var actionLabel = (running && running.key === step.key) ? 'Working…' : (STEP_ACTIONS[step.key] || 'Continue');
      var retry = !!(err && err.key === step.key);
      if (retry) {
        body.appendChild($el('p', { class: 'mcp-step-text mcp-step-error', style: 'color:#ef4444', textContent: err.detail }));
      }

      var primary = $el('button', { class: 'btn-primary', type: 'button',
        textContent: retry ? 'Try again' : actionLabel });
      if (running && running.key === step.key) primary.disabled = true;
      primary.onclick = function () { runAction(step); };
      // A quiet escape hatch to the existing manual entry form, for a user who would rather paste/enter the config
      // themselves than step through review. It reuses the review dialog's manual path (window.openMcpManualForm);
      // nothing about that path changes. Offered only while there is still a step to act on, not on the done screen.
      if (typeof window.openMcpManualForm === 'function') {
        var manual = $el('button', { class: 'mcp-manual-link', type: 'button', textContent: 'Configure manually' });
        manual.onclick = function () {
          close();
          window.openMcpManualForm(conn);
        };
        footer.appendChild(manual);
        footer.appendChild($el('span', { class: 'grow' }));
      }
      var cancel = $el('button', { class: 'btn-ghost', type: 'button', textContent: 'Cancel' });
      cancel.onclick = dismiss;
      footer.appendChild(cancel);
      if (!(typeof window.openMcpManualForm === 'function')) footer.appendChild($el('span', { class: 'grow' }));
      footer.appendChild(primary);

      // Step-specific body the action needs to read (the secrets fields). Built on render so the values survive a
      // re-render of the footer and the list.
      if (step.key === 'secrets' && !(running && running.key === 'secrets')) buildSecretFields(step);
    }

    // A small container for the secrets inputs, carried across renders so the user's typing is not lost.
    function buildSecretFields(step) {
      var holder = $el('div', { class: 'mcp-step-kv' });
      var names = String(step.detail || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean);
      names.forEach(function (name) {
        var field = $el('label', { class: 'mcp-step-field' });
        field.appendChild($el('span', { class: 'mcp-step-name', textContent: name }));
        var input = $el('input', { class: 'mcp-input', type: 'password', 'data-secret': name });
        field.appendChild(input);
        holder.appendChild(field);
      });
      body.appendChild(holder);
      body._secretHolder = holder;
    }

    function stepText(step) {
      if (step.state === 'failed' || step.state === 'blocked') {
        return step.detail || 'This step could not finish.';
      }
      if (step.key === 'review') return 'Review what this server can reach while it runs.';
      if (step.key === 'host') return step.detail || 'Allow this server to run on this computer with your access.';
      if (step.key === 'secrets') return 'Fill in the values this server needs. ' + (step.detail ? 'Missing: ' + step.detail : '');
      if (step.key === 'prepare') return 'Building what this server needs. This takes a few minutes and only happens once.';
      return 'Start the server and register its tools.';
    }

    // Each step is one POST (or the native host dialog) followed by a refetch of the row so the next render shows
    // the backend's fresh `setup`. The front end never advances by guessing: it re-reads the list every time.
    function runAction(step) {
      if (running) return Promise.resolve();
      err = null;
      running = { key: step.key };
      render();
      return stepAction(step)
        .then(function (result) {
          running = null;
          if (result && result.error) {
            // A failed step can change what the backend wants next (a start the sandbox refused now needs the host
            // step). Re-read the row; only when the same step is still current is the error shown for a retry.
            return refreshAndAdvance().then(function () {
              var now = steps[currentIndex(steps)];
              if (!now || now.key === step.key) err = { key: step.key, detail: result.error };
              render();
            });
          }
          return refreshAndAdvance();
        })
        .catch(function (e) {
          running = null;
          err = { key: step.key, detail: 'Network error — please try again.' };
          render();
        });
    }

    function stepAction(step) {
      var base = '/api/config/mcp/' + encodeURIComponent(conn.id);
      if (step.key === 'review') {
        return postJson(base + '/sandbox/approve', {}).then(function (r) {
          if (!r.ok) return { error: errorText(r.data, 'Could not approve this server.') };
          return postJson(base + '/sandbox/prepare', {}).then(function (p) {
            if (!p.ok) return { error: errorText(p.data, 'Approved, but its packages could not be prepared.') };
            var job = p.data && p.data.job;
            if (!job) return { error: 'The server did not report a preparation job.' };
            return pollPrepare(base, job, step);
          });
        });
      }
      if (step.key === 'prepare') {
        return postJson(base + '/sandbox/prepare', {}).then(function (p) {
          if (!p.ok) return { error: errorText(p.data, 'Could not prepare its packages.') };
          return pollPrepare(base, p.data && p.data.job, step);
        });
      }
      if (step.key === 'secrets') {
        var holder = body._secretHolder;
        var values = {};
        if (holder) holder.children.forEach(function (field) {
          var input = field.children && field.children[1];
          if (input && input.getAttribute) values[input.getAttribute('data-secret')] = input.value || '';
        });
        return postJson(base + '/complete-secrets', { values: values }).then(function (r) {
          if (!r.ok || (r.data && r.data.ok === false)) return { error: errorText(r.data, 'Could not save those values.') };
          return null;
        });
      }
      if (step.key === 'host') {
        var shell = window.gatorShell;
        if (!shell || typeof shell.requestHostConsent !== 'function') {
          return Promise.resolve({ error: 'Requesting host access needs the AI Gator desktop app.' });
        }
        return Promise.resolve(shell.requestHostConsent(conn.id)).then(function (res) {
          if (res && res.ok === false) return { error: res.error || 'The request was not approved.' };
          return null;
        });
      }
      // start: run a health check to start the server and learn whether it is up. A dead server answers HTTP 200 with
      // {ok:false,error}, so resp.ok alone is not success — read the body's own ok flag and show its plain reason.
      return postJson(base + '/health', {}).then(function (r) {
        if (!r.ok || (r.data && r.data.ok === false))
          return { error: errorText(r.data, 'The server did not start.') };
        return null;
      });
    }

    // Poll GET .../sandbox/prepare/{job} to done or failed, painting a real progress bar while it runs.
    function pollPrepare(base, job, step) {
      if (!job) return Promise.resolve({ error: 'No preparation job to wait on.' });
      return new Promise(function (resolve) {
        var bar = $el('div', { class: 'mcp-prog', role: 'progressbar' });
        bar.appendChild($el('i', { style: 'width:100%' }));
        body.appendChild(bar);
        body.appendChild($el('p', { class: 'mcp-resume', textContent: 'Gator tells you when it’s ready.' }));
        var tries = 0;
        function tick() {
          fetch(base + '/sandbox/prepare/' + encodeURIComponent(job)).then(function (r) { return r.json(); }).then(function (data) {
            if (!overlay) return resolve(null);
            if (data && data.state === 'done') return resolve(null);
            if (data && data.state === 'failed') return resolve({ error: data.error || 'Preparation failed.' });
            if (++tries > 900) return resolve({ error: 'Preparation is taking longer than expected.' });
            setTimeout(tick, 2000);
          }).catch(function () {
            if (++tries > 900) return resolve({ error: 'Preparation is taking longer than expected.' });
            setTimeout(tick, 2000);
          });
        }
        tick();
      });
    }

    // Re-read the row so the next render shows the backend's own `setup` (the only source of truth for progress).
    function refreshAndAdvance() {
      return fetch('/api/config/mcp').then(function (r) { return r.json(); }).then(function (data) {
        var row = ((data && data.connections) || []).find(function (c) { return c.id === conn.id; });
        if (row && Array.isArray(row.setup)) {
          conn.setup = row.setup;
          steps = row.setup;
        }
        render();
        // Completion is reported once, by the all-done screen's Done button (finish()). Advancing the queue here
        // would fire onDone and let the Done click fire it again.
      });
    }

    function postJson(url, payload) {
      return fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload || {}),
      }).then(function (resp) {
        return resp.json().then(function (data) { return { ok: resp.ok, data: data }; });
      });
    }

    function errorText(data, fallback) {
      var d = data && data.detail;
      if (d && typeof d === 'object') return d.error || fallback;
      if (typeof d === 'string') return d;
      return (data && data.error) || fallback;
    }

    render();
    handle.runAction = runAction;
    handle._render = render;
    handle._runAction = runAction;
    handle._setSteps = function (next) { steps = next; render(); };
    return handle;
  }

  window.openMcpSetupStepper = openMcpSetupStepper;
})();
