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
    secrets: 'Enter its keys',
    prepare: 'Prepare packages',
    start: 'Start it',
  };
  var STEP_TITLES = {
    review: 'Review access',
    host: 'Allow on this computer',
    secrets: 'Enter its keys',
    prepare: 'Prepare packages',
    start: 'Start it',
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

    function close() {
      if (overlay && overlay.parentNode) overlay.parentNode.removeChild(overlay);
      overlay = null;
    }
    closeBtn.onclick = close;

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

      // The step list: one row per step with its number, its name and its state, so every step is visible at a
      // glance (the mock's dot strip carries progress; naming each row adds the step name and state word the plan's
      // step list calls for). The current row is marked and focused; done rows are ticked; a failed/blocked row is
      // in the error colour and shows its detail.
      var list = $el('ol', { class: 'mcp-steps-list' });
      steps.forEach(function (s, i) {
        var cls = 'mcp-step-row';
        if (s.state === 'done') cls += ' done';
        else if (s.state === 'current') cls += ' cur';
        else if (s.state === 'failed' || s.state === 'blocked') cls += ' off';
        var dotCls = 'mcp-step-dot';
        if (s.state === 'done') dotCls += ' done';
        else if (s.state === 'current') dotCls += ' cur';
        else if (s.state === 'failed' || s.state === 'blocked') dotCls += ' off';
        var row = $el('li', { class: cls });
        if (i) row.appendChild($el('span', { class: 'mcp-step-ln' }));
        row.appendChild($el('span', { class: dotCls, textContent: s.state === 'done' ? '✓' : String(i + 1) }));
        row.appendChild($el('span', { class: 'mcp-step-name', textContent: label(s) }));
        var stateWord = s.state === 'done' ? 'Done'
          : s.state === 'current' ? 'current'
          : (s.state === 'failed' || s.state === 'blocked') ? 'Off'
          : 'Pending';
        row.appendChild($el('span', { class: 'mcp-step-state', textContent: stateWord }));
        list.appendChild(row);
      });
      strip.appendChild(list);
      strip.appendChild($el('span', { class: 'mcp-stepcap', textContent: 'Step ' + (cur + 1) + ' of ' + steps.length }));

      var step = steps[cur];
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: STEP_TITLES[step.key] || label(step) }));
      body.appendChild($el('p', { className: 'mcp-step-text', textContent: stepText(step) }));

      var primary = $el('button', { class: 'btn-primary', type: 'button', textContent: STEP_ACTIONS[step.key] || 'Continue' });
      primary.onclick = function () { runAction(step, primary); };
      var cancel = $el('button', { class: 'btn-ghost', type: 'button', textContent: 'Cancel' });
      cancel.onclick = close;
      footer.appendChild(cancel);
      footer.appendChild($el('span', { class: 'grow' }));
      footer.appendChild(primary);
    }

    function stepText(step) {
      if (step.state === 'failed' || step.state === 'blocked') {
        return step.detail || 'This step could not finish.';
      }
      if (step.key === 'review') return 'Review what this server can reach while it runs.';
      if (step.key === 'host') return step.detail || 'Allow this server to run on this computer with your access.';
      if (step.key === 'secrets') return 'Fill in the values this server needs. ' + (step.detail ? 'Missing: ' + step.detail : '');
      if (step.key === 'prepare') return 'Building what this server needs. This can take a minute and only happens once.';
      return 'Start the server and register its tools.';
    }

    // Wired in Task 2.
    function runAction(step, button) {
      if (typeof button === 'object' && button) button.disabled = true;
    }

    render();
    handle._render = render;
    handle._runAction = runAction;
    handle._setSteps = function (next) { steps = next; render(); };
    return handle;
  }

  window.openMcpSetupStepper = openMcpSetupStepper;
})();
