// One stepping dialog that finishes whatever setup a connection needs, for both entry points (the manual Connect
// flow and a skill/plugin install). It renders the backend's `setup` list and runs each step's one action. The front
// end never computes a step or a state: everything shown comes from the row's `setup` (marketplace/mcp_service
// .setup_steps). When a row has no `setup` (an older backend), the caller falls back to the existing review dialog.
//
// The backend's steps are review|host -> [secrets] -> [prepare] -> start. The user sees at most three: Allow (review or
// host), Secrets (only when values are missing) and Set up (prepare + start, which run by themselves once allowed).
(function () {
  'use strict';

  var PHASE_OF = { review: 'allow', host: 'allow', secrets: 'secrets', prepare: 'setup', start: 'setup' };
  var PHASE_LABELS = { allow: 'Allow', secrets: 'Secrets', setup: 'Set up' };
  var STILL_WORKING_MS = 20000;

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

  // The index of the step the user acts on: the backend marks exactly one "current". If a row is momentarily all
  // done or failed, fall back to the first not-done step, else the last.
  function currentIndex(steps) {
    var i = steps.findIndex(function (s) { return s.state === 'current'; });
    if (i !== -1) return i;
    i = steps.findIndex(function (s) { return s.state !== 'done'; });
    return i !== -1 ? i : steps.length - 1;
  }

  // Group the backend's steps into the few the user sees. A group is done when all its steps are, failed/blocked when
  // any is, current when one of its steps is.
  function phasesOf(steps) {
    var out = [];
    var at = {};
    steps.forEach(function (s) {
      var k = PHASE_OF[s.key] || s.key;
      if (!(k in at)) { at[k] = out.length; out.push({ key: k, label: PHASE_LABELS[k] || k, steps: [] }); }
      out[at[k]].steps.push(s);
    });
    out.forEach(function (p) {
      var st = p.steps.map(function (s) { return s.state; });
      p.state = st.indexOf('failed') !== -1 ? 'failed'
        : st.indexOf('blocked') !== -1 ? 'blocked'
        : st.every(function (x) { return x === 'done'; }) ? 'done'
        : st.indexOf('current') !== -1 ? 'current' : 'pending';
    });
    return out;
  }

  function openMcpSetupStepper(conn, opts) {
    opts = opts || {};
    var steps = Array.isArray(conn.setup) ? conn.setup : [];
    var name = conn.name || conn.id;
    var running = null;   // {key} while that step's action is in flight
    var err = null;       // {key, detail, declined} when the current step's action failed
    var notice = '';      // a neutral line above the Allow copy (the sandbox sent the user back here)
    var slow = false;     // the running step has taken longer than STILL_WORKING_MS
    var hintTimer = null;
    var abandoned = false; // the user left before anything was running, so nothing should start on its own
    var inflight = null;  // the promise of the action chain in flight
    var latestRow = null;
    var root = document.getElementById('mcp-modal-root');
    if (!root) return { close: function () {} };

    var overlay = $el('div', { class: 'mcp-modal-overlay', role: 'presentation' });
    var modal = $el('div', {
      class: 'mcp-modal',
      role: 'dialog',
      'aria-modal': 'true',
      'aria-label': 'Finish setting up ' + name,
    });
    overlay.appendChild(modal);
    root.appendChild(overlay);

    var header = $el('div', { className: 'mcp-modal-header' });
    var backBtn = $el('button', { class: 'mcp-modal-back', type: 'button', 'aria-label': 'Back', textContent: '‹' });
    backBtn.style.visibility = 'hidden';
    var title = $el('span', { className: 'mcp-modal-title', textContent: opts.title || name || 'Set up server' });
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
      stopHint();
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

    // The user left before finishing (Cancel, × or Esc): close and tell the caller, so an install queue can move on to
    // the next server. Leaving while a step is running does not stop it — setup keeps going in the background; leaving
    // before anything runs means nothing will start on its own.
    function dismiss() {
      if (!running) abandoned = true;
      close();
      if (finished) return;
      finished = true;
      if (typeof opts.onClose === 'function') opts.onClose(conn);
    }
    closeBtn.onclick = dismiss;

    function startHint() {
      stopHint();
      slow = false;
      hintTimer = setTimeout(function () { slow = true; render(); }, STILL_WORKING_MS);
      if (hintTimer && hintTimer.unref) hintTimer.unref();
    }
    function stopHint() {
      if (hintTimer) clearTimeout(hintTimer);
      hintTimer = null;
      slow = false;
    }

    // Prepare and Start run on their own once the user has allowed the server; only a step that has not failed does.
    function isAuto(step) {
      return !!step && (step.key === 'prepare' || step.key === 'start') && step.state === 'current' && !err;
    }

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
      var step = steps[cur];
      var phases = phasesOf(steps);
      var curPhase = phases.findIndex(function (p) { return p.steps.indexOf(step) !== -1; });

      // A quiet chain of dots, one per phase the user sees: done ones carry a check, the current one is filled, a
      // failed/blocked one is red. Each dot keeps its name + state as screen-reader text.
      var chain = $el('ol', { class: 'mcp-dots', 'aria-label': 'Setup steps' });
      phases.forEach(function (p, i) {
        if (i) chain.appendChild($el('li', { class: 'mcp-step-ln', 'aria-hidden': 'true' }));
        var bad = p.state === 'failed' || p.state === 'blocked' ||
          (!!err && !err.declined && p.steps.some(function (s) { return s.key === err.key; }));
        var dotCls = 'mcp-step-dot';
        if (bad) dotCls += ' off';
        else if (p.state === 'done') dotCls += ' done';
        else if (i === curPhase) dotCls += ' cur';
        var stateWord = bad ? 'needs attention' : p.state === 'done' ? 'done' : i === curPhase ? 'current step' : 'pending';
        var dot = $el('li', { class: dotCls, 'aria-label': p.label + ' — ' + stateWord,
          textContent: !bad && p.state === 'done' ? '✓' : String(i + 1) });
        if (i === curPhase) dot.setAttribute('aria-current', 'step');
        dot.setAttribute('title', p.label);
        chain.appendChild(dot);
      });
      strip.appendChild(chain);
      strip.appendChild($el('span', { class: 'mcp-stepcap', textContent: 'Step ' + (curPhase + 1) + ' of ' + phases.length }));

      if (steps.every(function (s) { return s.state === 'done'; })) return renderConnected();
      if (running && running.key !== 'host') return renderRunning(running.key);
      if (isAuto(step)) return renderRunning(step.key);
      if (err && (step.key === 'prepare' || step.key === 'start')) return renderFailure(step, err.detail, true);
      if (step.state === 'failed' || step.state === 'blocked') {
        return renderFailure(step, step.detail || 'This step could not finish.', step.state !== 'blocked');
      }
      if (step.key === 'secrets') return renderSecrets(step);
      return renderAllow(step);
    }

    function manualLink() {
      if (opts.entry !== 'connect' || typeof window.openMcpManualForm !== 'function') return null;
      var manual = $el('button', { class: 'mcp-manual-link', type: 'button', textContent: 'Configure manually' });
      manual.onclick = function () {
        close();
        window.openMcpManualForm(conn);
      };
      return manual;
    }

    // Allow and Secrets: the user acts. Cancel and Configure manually on the left, the one primary action on the right.
    function footerWith(primary, cancelLabel) {
      var manual = manualLink();
      if (manual) footer.appendChild(manual);
      footer.appendChild($el('span', { class: 'grow' }));
      var cancel = $el('button', { class: 'btn-ghost', type: 'button', textContent: cancelLabel || 'Cancel' });
      cancel.onclick = dismiss;
      footer.appendChild(cancel);
      if (primary) footer.appendChild(primary);
    }

    function renderAllow(step) {
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: 'Allow ' + name + ' to run on this computer' }));
      if (notice) body.appendChild($el('p', { class: 'mcp-step-text', textContent: notice }));
      body.appendChild($el('p', { className: 'mcp-step-text', textContent: step.key === 'host'
        ? name + ' runs a program on your computer with your access to files and the network. Gator has checked what it asks for. Windows will ask you to confirm.'
        : name + ' runs a program in a protected sandbox on your computer. Gator has checked what it asks for.' }));
      var prereq = opts.prerequisite || conn.prerequisite_warning;
      if (prereq) body.appendChild($el('p', { class: 'mcp-prereq-warning', textContent: prereq }));
      var waiting = !!(running && running.key === 'host');
      if (err && err.declined) {
        body.appendChild($el('p', { class: 'mcp-step-text', textContent: err.detail }));
      } else if (err) {
        body.appendChild($el('p', { class: 'mcp-step-text mcp-step-error', textContent: err.detail }));
      }
      var primary = $el('button', { class: 'btn-primary', type: 'button',
        textContent: waiting ? 'Waiting for Windows…' : err ? 'Try again' : 'Allow and set up' });
      if (waiting) primary.disabled = true;
      primary.onclick = function () { runAction(step); };
      footerWith(primary);
    }

    function renderSecrets(step) {
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: 'Secrets' }));
      body.appendChild($el('p', { className: 'mcp-step-text',
        textContent: 'Fill in the values this server needs. ' + (step.detail ? 'Missing: ' + step.detail : '') }));
      if (err) body.appendChild($el('p', { class: 'mcp-step-text mcp-step-error', textContent: err.detail }));
      buildSecretFields(step);
      var primary = $el('button', { class: 'btn-primary', type: 'button', textContent: err ? 'Try again' : 'Continue' });
      primary.onclick = function () { runAction(step); };
      footerWith(primary);
    }

    // One indeterminate bar and one status line that is replaced, never stacked. No percent and no timer: the backend
    // job is what advances, and the page only says that it is working.
    function renderRunning(key) {
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: 'Setting up ' + name }));
      var bar = $el('div', { class: 'mcp-prog', role: 'progressbar', 'aria-label': 'Setting up ' + name });
      bar.appendChild($el('i'));
      body.appendChild(bar);
      var status = $el('div', { class: 'mcp-run-status', role: 'status', 'aria-live': 'polite' });
      status.appendChild($el('p', { class: 'mcp-step-text',
        textContent: key === 'start' ? 'Starting ' + name + '…' : 'Preparing packages…' }));
      if (slow) status.appendChild($el('p', { class: 'mcp-step-text', textContent: 'Still working. The first run can take a few minutes.' }));
      body.appendChild(status);
      footer.appendChild($el('span', { class: 'grow' }));
      var bg = $el('button', { class: 'btn-ghost', type: 'button', textContent: 'Close, keep going in the background' });
      bg.onclick = dismiss;
      footer.appendChild(bg);
    }

    // A real failure only: the backend reported failed/blocked, or an action returned an error. A blocked server cannot
    // be retried, so only Close is offered.
    function renderFailure(step, detail, canRetry) {
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: name + ' didn’t start' }));
      body.appendChild($el('p', { class: 'mcp-step-text mcp-step-error', textContent: detail }));
      var primary = null;
      if (canRetry) {
        primary = $el('button', { class: 'btn-primary', type: 'button', textContent: 'Try again' });
        primary.onclick = function () { runAction(step); };
      }
      footerWith(primary, 'Close');
    }

    function renderConnected() {
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: name + ' is ready' }));
      var tools = Number(conn.tool_count) || 0;
      body.appendChild($el('p', { className: 'mcp-step-text',
        textContent: (tools > 0 ? tools + ' tool' + (tools === 1 ? '' : 's') + ' available. ' : '') + 'Type / in chat to use them.' }));
      var doneBtn = $el('button', { class: 'btn-primary', type: 'button', textContent: 'Done' });
      doneBtn.onclick = finish;
      footer.appendChild($el('span', { class: 'grow' }));
      footer.appendChild(doneBtn);
      if (doneBtn.focus) doneBtn.focus();
    }

    // A small container for the secrets inputs, carried across renders so the user's typing is not lost.
    function buildSecretFields(step) {
      var holder = $el('div', { class: 'mcp-step-kv' });
      var names = String(step.detail || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean);
      names.forEach(function (n) {
        var field = $el('label', { class: 'mcp-step-field' });
        field.appendChild($el('span', { class: 'mcp-step-name', textContent: n }));
        var input = $el('input', { class: 'mcp-input', type: 'password', 'data-secret': n });
        field.appendChild(input);
        holder.appendChild(field);
      });
      body.appendChild(holder);
      body._secretHolder = holder;
    }

    // Each step is one POST (or the native host dialog) followed by a refetch of the row so the next render shows
    // the backend's fresh `setup`. The front end never advances by guessing: it re-reads the list every time. After the
    // refetch, a step that runs by itself (prepare, start) is started without another click.
    function runAction(step) {
      if (running) return inflight || Promise.resolve();
      err = null;
      notice = '';
      running = { key: step.key };
      if (step.key !== 'host') startHint();
      render();
      var chain = stepAction(step)
        .then(function (result) {
          running = null;
          stopHint();
          if (result && result.error) {
            // A failed step can change what the backend wants next (a start the sandbox refused now needs Allow).
            // Re-read the row: if the user is sent to Allow or Secrets, say so quietly; otherwise show the failure.
            return refreshAndAdvance().then(function () {
              var now = steps[currentIndex(steps)];
              var userStep = now && (now.key === 'host' || now.key === 'review' || now.key === 'secrets');
              if (userStep && now.key !== step.key) notice = now.key === 'host' ? 'Needs Allow' : '';
              else if (now) err = { key: now.key, detail: result.error, declined: !!result.declined };
              render();
            });
          }
          return refreshAndAdvance().then(autoRunNext);
        })
        .catch(function () {
          running = null;
          stopHint();
          err = { key: step.key, detail: 'Network error — please try again.' };
          render();
        });
      inflight = chain;
      return chain;
    }

    function autoRunNext() {
      if (abandoned) return null;
      var next = steps[currentIndex(steps)];
      if (!isAuto(next)) return null;
      return runAction(next);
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
            return pollPrepare(base, job);
          });
        });
      }
      if (step.key === 'prepare') {
        return postJson(base + '/sandbox/prepare', {}).then(function (p) {
          if (!p.ok) return { error: errorText(p.data, 'Could not prepare its packages.') };
          return pollPrepare(base, p.data && p.data.job);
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
          if (res && res.ok === false) {
            if (res.cancelled) return { error: 'Not allowed. Nothing was installed or started.', declined: true };
            return { error: res.error || 'The request was not approved.' };
          }
          return null;
        });
      }
      // start: once the host is allowed the backend begins connecting by itself; wait for that rather than starting a
      // second copy, then run a health check to learn whether the server is up. A dead server answers HTTP 200 with
      // {ok:false,error}, so resp.ok alone is not success — read the body's own ok flag and show its plain reason.
      return waitWhileConnecting().then(function () {
        // The backend already connected it and discovered its tools; a second round trip would only add waiting.
        if (latestRow && latestRow.connect_status === 'healthy') return null;
        return postJson(base + '/health', {}).then(function (r) {
          if (!r.ok || (r.data && r.data.ok === false))
            return { error: errorText(r.data, 'The server did not start.') };
          return null;
        });
      });
    }

    function waitWhileConnecting() {
      return new Promise(function (resolve) {
        var tries = 0;
        function tick() {
          fetch('/api/config/mcp').then(function (r) { return r.json(); }).then(function (data) {
            var row = ((data && data.connections) || []).find(function (c) { return c.id === conn.id; });
            latestRow = row || latestRow;
            if (!row || row.connect_status !== 'connecting' || ++tries > 400) return resolve();
            setTimeout(tick, 1500);
          }).catch(function () { resolve(); });
        }
        tick();
      });
    }

    // Poll GET .../sandbox/prepare/{job} to done or failed. Polling goes on if the dialog was closed (setup keeps going
    // in the background); only render() is a no-op then.
    function pollPrepare(base, job) {
      if (!job) return Promise.resolve({ error: 'No preparation job to wait on.' });
      return new Promise(function (resolve) {
        var tries = 0;
        function tick() {
          fetch(base + '/sandbox/prepare/' + encodeURIComponent(job)).then(function (r) { return r.json(); }).then(function (data) {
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
        if (row) {
          latestRow = row;
          if (row.tool_count != null) conn.tool_count = row.tool_count;
          if (Array.isArray(row.setup)) {
            conn.setup = row.setup;
            steps = row.setup;
          }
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
    inflight = autoRunNext();
    handle.runAction = runAction;
    handle.whenIdle = function () { return inflight || Promise.resolve(); };
    handle._render = render;
    handle._runAction = runAction;
    handle._setSteps = function (next) { steps = next; render(); };
    return handle;
  }

  window.openMcpSetupStepper = openMcpSetupStepper;
})();
