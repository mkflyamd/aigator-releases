// One stepping dialog that finishes whatever setup a connection needs, for both entry points (the manual Connect
// flow and a skill/plugin install). It renders the backend's `setup` list and runs each step's one action. The front
// end never computes a step or a state: everything shown comes from the row's `setup` (marketplace/mcp_service
// .setup_steps). When a row has no `setup` (an older backend), the caller falls back to the existing review dialog.
//
// The backend's steps are review|host -> [secrets] -> [prepare] -> start. The user sees at most three: Allow (review or
// host), Secrets (only when values are missing) and Set up (prepare + start, which run by themselves once allowed).
(function () {
  'use strict';

  var PHASE_OF = {
    review: 'allow',
    host: 'allow',
    secrets: 'secrets', // pragma: allowlist secret
    prepare: 'setup',
    start: 'setup',
  };
  var PHASE_LABELS = { allow: 'Allow', secrets: 'Secrets', setup: 'Set up' }; // pragma: allowlist secret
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

  // A pasted server's name is its id ("linear"); show it with a capital. A name that already has capitals is left alone.
  function prettyName(n) {
    var s = String(n || '');
    return s && s === s.toLowerCase() ? s.charAt(0).toUpperCase() + s.slice(1) : s;
  }

  // The one line a server's declaration lets us say about what it can reach, for the Review permissions screen. Returns
  // rows only for what the backend actually sent; a missing declaration yields no rows.
  function permissionRows(decl) {
    if (!decl || typeof decl !== 'object') return [];
    var rows = [];
    var read = (decl.fs_read || []).concat(
      decl.server_dir ? ['the folder it is installed in'] : [],
    );
    var write = decl.fs_write || [];
    var files = [];
    if (read.length) files.push('Read only: ' + read.join(', '));
    if (write.length) files.push('Can change: ' + write.join(', '));
    if (files.length) rows.push({ key: 'Files', value: files.join('. ') });
    rows.push({ key: 'Internet', value: decl.network ? 'Can reach the internet' : 'None' });
    return rows;
  }

  // The command line and environment the server will be started with, from the row's hints. Environment values are
  // always shown fully masked (the hint's trailing characters are dropped).
  function whatWillRun(conn) {
    var cmd = conn && conn.command_hint;
    if (!cmd) return [];
    var args = Array.isArray(conn.args_hint) ? conn.args_hint : [];
    var lines = [[cmd].concat(args).join(' ')];
    var env = conn.env_hint && typeof conn.env_hint === 'object' ? conn.env_hint : {};
    Object.keys(env).forEach(function (k) {
      lines.push(k + '=••••••••');
    });
    return lines;
  }

  // The index of the step the user acts on: the backend marks exactly one "current". If a row is momentarily all
  // done or failed, fall back to the first not-done step, else the last.
  function currentIndex(steps) {
    var i = steps.findIndex(function (s) {
      return s.state === 'current';
    });
    if (i !== -1) return i;
    i = steps.findIndex(function (s) {
      return s.state !== 'done';
    });
    return i !== -1 ? i : steps.length - 1;
  }

  // Group the backend's steps into the few the user sees. A group is done when all its steps are, failed/blocked when
  // any is, current when one of its steps is.
  function phasesOf(steps) {
    var out = [];
    var at = {};
    steps.forEach(function (s) {
      var k = PHASE_OF[s.key] || s.key;
      if (!(k in at)) {
        at[k] = out.length;
        out.push({ key: k, label: PHASE_LABELS[k] || k, steps: [] });
      }
      out[at[k]].steps.push(s);
    });
    out.forEach(function (p) {
      var st = p.steps.map(function (s) {
        return s.state;
      });
      p.state =
        st.indexOf('failed') !== -1
          ? 'failed'
          : st.indexOf('blocked') !== -1
            ? 'blocked'
            : st.every(function (x) {
                  return x === 'done';
                })
              ? 'done'
              : st.indexOf('current') !== -1
                ? 'current'
                : 'pending';
    });
    return out;
  }

  function openMcpSetupStepper(conn, opts) {
    opts = opts || {};
    var steps = Array.isArray(conn.setup) ? conn.setup : [];
    var name = prettyName(conn.name || conn.id);
    var running = null; // {key} while that step's action is in flight
    var err = null; // {key, detail, declined} when the current step's action failed
    var notice = false; // the backend sent the user back to Allow after an attempt: say so, neutrally
    var preview = null; // GET .../sandbox, read once for the Review permissions rows
    var previewAsked = false;
    var slow = false; // the running step has taken longer than STILL_WORKING_MS
    var hintTimer = null;
    var abandoned = false; // the user left before anything was running, so nothing should start on its own
    var runShown = false; // "Show what will run" is open
    var attempted = false; // an action has run (allowed or started), so Back no longer applies
    var inflight = null; // the promise of the action chain in flight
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
    var backBtn = $el('button', {
      class: 'mcp-modal-back',
      type: 'button',
      'aria-label': 'Back',
      textContent: '‹',
    });
    backBtn.style.visibility = 'hidden';
    var title = $el('span', {
      className: 'mcp-modal-title',
      textContent: opts.title || name || 'Set up server',
    });
    var closeBtn = $el('button', {
      className: 'mcp-modal-close',
      type: 'button',
      'aria-label': 'Close',
      textContent: '×',
    });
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

    backBtn.onclick = function () {
      if (finished || attempted || running) return;
      abandoned = true;
      finished = true;
      close();
      opts.onBack(conn);
    };

    function startHint() {
      if (hintTimer || slow) return;
      hintTimer = setTimeout(function () {
        slow = true;
        render();
      }, STILL_WORKING_MS);
      if (hintTimer && hintTimer.unref) hintTimer.unref();
    }
    function stopHint() {
      if (hintTimer) clearTimeout(hintTimer);
      hintTimer = null;
      slow = false;
    }

    // Prepare and Start run on their own once the user has allowed the server; only a step that has not failed does.
    function isAuto(step) {
      return (
        !!step &&
        (step.key === 'prepare' || step.key === 'start') &&
        step.state === 'current' &&
        !err
      );
    }

    function render() {
      if (!overlay) return;
      clear(strip);
      clear(body);
      clear(footer);
      if (!steps.length) {
        body.appendChild(
          $el('p', { className: 'mcp-step-text', textContent: 'This server is ready.' }),
        );
        return;
      }
      var cur = currentIndex(steps);
      var step = steps[cur];
      var phases = phasesOf(steps);
      var curPhase = phases.findIndex(function (p) {
        return p.steps.indexOf(step) !== -1;
      });

      // A quiet chain of dots, one per phase the user sees: done ones carry a check, the current one is filled, a
      // failed/blocked one is red. Each dot keeps its name + state as screen-reader text.
      var chain = $el('ol', { class: 'mcp-dots', 'aria-label': 'Setup steps' });
      phases.forEach(function (p, i) {
        if (i) chain.appendChild($el('li', { class: 'mcp-step-ln', 'aria-hidden': 'true' }));
        var bad =
          p.state === 'failed' ||
          p.state === 'blocked' ||
          (!!err &&
            !err.declined &&
            p.steps.some(function (s) {
              return s.key === err.key;
            }));
        var dotCls = 'mcp-step-dot';
        if (bad) dotCls += ' off';
        else if (p.state === 'done') dotCls += ' done';
        else if (i === curPhase) dotCls += ' cur';
        var stateWord = bad
          ? 'needs attention'
          : p.state === 'done'
            ? 'done'
            : i === curPhase
              ? 'current step'
              : 'pending';
        var dot = $el('li', { class: dotCls }, [
          !bad && p.state === 'done' ? '✓' : String(i + 1),
          $el('span', { class: 'sr-only', textContent: p.label + ', ' + stateWord }),
        ]);
        if (i === curPhase) dot.setAttribute('aria-current', 'step');
        dot.setAttribute('title', p.label);
        chain.appendChild(dot);
      });
      strip.appendChild(chain);
      var allDone = steps.every(function (s) {
        return s.state === 'done';
      });

      // Back is offered only on the first Allow screen of a flow that has a screen to go back to, and only while
      // nothing has been allowed or started: the caller discards the record it saved and reopens its paste screen.
      var canBack =
        typeof opts.onBack === 'function' &&
        !attempted &&
        !running &&
        cur === 0 &&
        (step.key === 'review' || step.key === 'host') &&
        step.state === 'current';
      backBtn.style.visibility = canBack ? 'visible' : 'hidden';

      if (allDone) return renderConnected();
      if (running && running.key !== 'host') return renderRunning(running.key);
      if (isAuto(step)) return renderRunning(step.key);
      // When a prepare or start step fails because the backend says consent/approval is needed, show the Allow
      // screen, not a failure: the user needs to approve, not "try again". The prepare step's backend connect thread
      // and the start step's wait can both find the server refused; launch.state says which approval it wants.
      if (
        err &&
        (step.key === 'prepare' || step.key === 'start') &&
        latestRow &&
        latestRow.launch
      ) {
        if (latestRow.launch.state === 'needs_host') {
          err = null;
          notice = true;
          return renderAllow({ key: 'host', state: step.state, detail: step.detail });
        }
        if (latestRow.launch.state === 'needs_review') {
          err = null;
          notice = true;
          return renderAllow({ key: 'review', state: step.state, detail: step.detail });
        }
      }
      if (err && (step.key === 'prepare' || step.key === 'start'))
        return renderFailure(step, err.detail, true);
      if (step.state === 'failed' || step.state === 'blocked') {
        return renderFailure(
          step,
          step.detail || 'This step could not finish.',
          step.state !== 'blocked',
        );
      }
      if (step.key === 'secrets') return renderSecrets(step);
      return renderAllow(step);
    }

    function manualLink() {
      if (opts.entry !== 'connect' || typeof window.openMcpManualForm !== 'function') return null;
      var manual = $el('button', {
        class: 'mcp-manual-link',
        type: 'button',
        textContent: 'Configure manually',
      });
      manual.onclick = function () {
        close();
        window.openMcpManualForm(conn);
      };
      return manual;
    }

    // Allow and Secrets: the user acts. Configure manually (connect entry only) on the left, the leave button beside the
    // one primary action on the right. A skill install says "Skip this server": the server stays Off and listed.
    function footerWith(primary, cancelLabel, noManual) {
      var manual = noManual ? null : manualLink();
      if (manual) footer.appendChild(manual);
      footer.appendChild($el('span', { class: 'grow' }));
      var cancel = $el('button', {
        class: 'btn-ghost',
        type: 'button',
        textContent: cancelLabel || (opts.entry === 'install' ? 'Skip this server' : 'Cancel'),
      });
      cancel.onclick = dismiss;
      footer.appendChild(cancel);
      if (primary) footer.appendChild(primary);
      focusPrimary(primary);
    }

    function focusPrimary(el) {
      if (el && !el.disabled && typeof el.focus === 'function') el.focus();
    }

    // A quiet status box: a pill that names the state and one plain sentence. Off is the only red one.
    function statusBox(pill, tone, text, heading) {
      var tx = $el('span', { class: 'tx' });
      if (heading) tx.appendChild($el('b', { textContent: heading }));
      tx.appendChild(document.createTextNode(text));
      return $el('div', { class: 'mcp-cannot' }, [
        $el('span', { class: 'pill ' + tone, textContent: pill }),
        tx,
      ]);
    }

    // Which shape this server is: it runs in the sandbox (review), on this computer (host), or is hosted (neither).
    function flowKind() {
      var keys = steps.map(function (s) {
        return s.key;
      });
      return keys.indexOf('review') !== -1
        ? 'sandbox'
        : keys.indexOf('host') !== -1
          ? 'host'
          : 'hosted';
    }
    function secretsFollow(step) {
      var at = steps.indexOf(step);
      return steps.slice(at + 1).some(function (s) {
        return s.key === 'secrets';
      });
    }

    // What the user is asked to approve, read once. A failed read leaves the rows out rather than inventing them.
    function loadPreview() {
      if (previewAsked) return;
      previewAsked = true;
      fetch('/api/config/mcp/' + encodeURIComponent(conn.id) + '/sandbox')
        .then(function (r) {
          return r.ok ? r.json() : null;
        })
        .then(function (data) {
          if (data && data.declaration) {
            preview = data;
            render();
          }
        })
        .catch(function () {});
    }

    function renderAllow(step) {
      var review = step.key === 'review';
      var noDesktop = !!(err && err.noDesktop);
      body.appendChild(
        $el('h3', {
          className: 'mcp-step-title',
          textContent: review ? 'Review permissions' : 'Allow ' + name + ' to run on this computer',
        }),
      );
      if (review) {
        loadPreview();
        body.appendChild(
          $el('p', {
            className: 'mcp-step-text',
            textContent:
              name +
              ' runs in Gator’s sandbox and can reach only the following. Nothing else on this computer.',
          }),
        );
        var rows = permissionRows(preview && preview.declaration);
        if (rows.length) {
          var kv = $el('div', { class: 'mcp-kv' });
          rows.forEach(function (r) {
            kv.appendChild(
              $el('div', { class: 'mcp-kv-row' }, [
                $el('span', { class: 'mcp-kv-k', textContent: r.key }),
                $el('span', { class: 'mcp-kv-v', textContent: r.value }),
              ]),
            );
          });
          body.appendChild(kv);
        }
      } else {
        body.appendChild(
          $el('p', {
            className: 'mcp-step-text',
            textContent:
              name +
              ' runs a program on your computer with your access to files and the network. ' +
              'Windows will ask you to confirm.',
          }),
        );
      }
      var runLines = whatWillRun(conn);
      if (runLines.length) {
        var runCode = $el('pre', { class: 'mcp-whatrun-code', textContent: runLines.join('\n') });
        runCode.hidden = !runShown;
        var runBtn = $el('button', {
          type: 'button',
          class: 'mcp-whatrun-btn',
          'aria-expanded': runShown ? 'true' : 'false',
          textContent: 'Show what will run',
        });
        runBtn.onclick = function () {
          runShown = !runShown;
          runBtn.setAttribute('aria-expanded', runShown ? 'true' : 'false');
          runCode.hidden = !runShown;
        };
        body.appendChild($el('div', { class: 'mcp-whatrun' }, [runBtn, runCode]));
      }
      var prereq = opts.prerequisite || conn.prerequisite_warning;
      if (prereq) body.appendChild(statusBox('Needs', 'p-warn', prereq));
      var waiting = !!(running && running.key === 'host');
      if (notice && !err) {
        body.appendChild(statusBox('Needs Allow', 'p-idle', name + ' needs your approval to run.'));
      }
      if (err && err.declined) {
        body.appendChild(statusBox('Not allowed', 'p-idle', err.detail));
      } else if (noDesktop) {
        body.appendChild(
          statusBox(
            'Off',
            'p-err',
            'You’re in the browser. Open Gator on this computer and try again, or use a hosted server that runs in the cloud.',
            'This needs the Gator desktop app',
          ),
        );
      } else if (err) {
        body.appendChild(statusBox('Off', 'p-err', err.detail));
      }
      if (noDesktop) return footerWith(null, 'Close', true);
      var primary = $el('button', { class: 'btn-primary', type: 'button' });
      if (waiting) primary.textContent = 'Waiting for Windows…';
      else if (err) primary.textContent = 'Try again';
      else if (review)
        primary.textContent = secretsFollow(step) ? 'Continue' : 'Approve and set up';
      else primary.textContent = secretsFollow(step) ? 'Allow and continue' : 'Allow and set up';
      // An Approval step whose previous attempt failed because approval was needed (not a crash) still says Approve.
      if (
        err &&
        err.detail &&
        err.detail.indexOf('needs your approval before it can start') !== -1
      ) {
        primary.textContent = 'Approve';
      }
      if (waiting) primary.disabled = true;
      primary.onclick = function () {
        runAction(step);
      };
      footerWith(primary);
    }

    function renderSecrets(step) {
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: 'Secrets' }));
      body.appendChild(
        $el('p', {
          className: 'mcp-step-text',
          textContent:
            'Fill in the values this server needs. ' +
            (step.detail ? 'Missing: ' + step.detail : ''),
        }),
      );
      if (err) body.appendChild(statusBox('Off', 'p-err', err.detail));
      buildSecretFields(step);
      var primary = $el('button', {
        class: 'btn-primary',
        type: 'button',
        textContent: err ? 'Try again' : 'Continue',
      });
      primary.onclick = function () {
        runAction(step);
      };
      footerWith(primary);
      var first =
        body._secretHolder &&
        body._secretHolder.querySelector &&
        body._secretHolder.querySelector('input');
      if (first && first.focus) first.focus();
    }

    // Progress bar (matching mock) with a phase label, Cancel button, and elapsed time.
    // Only the prepare step shows the progress bar + phase tracking. The start step shows
    // connecting status (the backend already started the server; we just wait for it).
    function renderRunning(key) {
      var kind = flowKind();
      var starting = key === 'start';
      var why =
        kind === 'hosted'
          ? 'Gator is connecting to ' + name + ' and checking that it answers.'
          : kind === 'sandbox'
            ? 'Gator runs ' +
              name +
              ' in its own sandbox, so it can reach only what you approved. Building it takes a few minutes the first time, then it starts instantly.'
            : name +
              ' runs on your computer, so Gator is downloading what it needs first. The first run takes a few minutes, then it starts instantly.';
      body.appendChild($el('h3', { className: 'mcp-step-title', textContent: 'Set up ' + name }));

      if (!starting) {
        body.appendChild($el('p', { class: 'mcp-step-text', textContent: why }));
        // Prepare step: progress bar + phase label + cancel + elapsed
        var progBar = $el('div', {
          class: 'mcp-prog',
          role: 'progressbar',
          'aria-label': 'Preparation progress',
        });
        var progFill = $el('span', {
          id: '_mcp_prog_fill',
          style: 'display:block;height:100%;border-radius:99px;transition:width 0.3s',
        });
        progFill.style.width = '0%';
        progFill.style.background = 'var(--accent,#4ade80)';
        progBar.appendChild(progFill);
        body.appendChild(progBar);

        var stage = $el('div', { class: 'mcp-stage' });
        var stageLabel = $el('span', { id: '_mcp_stage_label', textContent: 'Starting…' });
        var stagePill = $el('span', {
          class: 'pill p-idle chk',
          id: '_mcp_stage_pill',
          textContent: 'Working',
        });
        stage.appendChild(stageLabel);
        stage.appendChild(stagePill);
        body.appendChild(stage);

        body.appendChild(
          $el('p', {
            class: 'mcp-resume',
            id: '_mcp_progress_note',
            textContent: "Gator tells you when it's ready",
          }),
        );

        footer.appendChild($el('span', { class: 'grow' }));
        var bg = $el('button', {
          class: 'btn-ghost',
          type: 'button',
          textContent: 'Close, keep going in the background',
        });
        bg.onclick = dismiss;
        footer.appendChild(bg);

        var cancelBtn = $el('button', {
          class: 'btn-ghost',
          id: '_mcp_cancel_btn',
          type: 'button',
          textContent: 'Cancel',
        });
        cancelBtn.onclick = function () {
          cancelBtn.disabled = true;
          cancelBtn.textContent = 'Cancelling…';
          if (typeof _mcp_cancelJob === 'function') _mcp_cancelJob();
        };
        footer.appendChild(cancelBtn);
        focusPrimary(bg);
      } else {
        // Start step: the backend is already connecting, so there is nothing to measure. The Gator loader and one
        // status line say it is working; the "still working" line joins after 20 seconds.
        var line =
          kind === 'hosted'
            ? 'Connecting to ' + name + '…'
            : kind === 'sandbox'
              ? 'Starting ' + name + ' in its sandbox…'
              : 'Starting ' + name + '…';
        body.appendChild(
          $el('div', { class: 'gator-loading', 'aria-hidden': 'true' }, [
            $el('div', { class: 'gator-loading-icon' }, [
              $el('span', { class: 'gator-chomp', textContent: '🐊' }),
              $el('span', { class: 'gator-dots' }, [
                $el('span', { textContent: '.' }),
                $el('span', { textContent: '.' }),
                $el('span', { textContent: '.' }),
              ]),
            ]),
          ]),
        );
        var status = $el('div', { class: 'mcp-run-status', role: 'status', 'aria-live': 'polite' });
        status.appendChild($el('p', { class: 'mcp-status', textContent: line }));
        body.appendChild(status);
        body.appendChild($el('p', { class: 'mcp-step-text', textContent: why }));

        footer.appendChild($el('span', { class: 'grow' }));
        var bg2 = $el('button', {
          class: 'btn-ghost',
          type: 'button',
          textContent: 'Close, keep going in the background',
        });
        bg2.onclick = dismiss;
        footer.appendChild(bg2);
        focusPrimary(bg2);
      }
      if (slow)
        body.appendChild(
          $el('p', {
            class: 'mcp-status sub',
            role: 'status',
            textContent: 'Still working. This only happens the first time.',
          }),
        );
    }

    // A real failure only: the backend reported failed/blocked, or an action returned an error. A blocked server cannot
    // be retried, so only Close is offered. "Configure manually" is not offered here: the same server would fail again.
    function renderFailure(step, detail, canRetry) {
      body.appendChild(
        $el('h3', { className: 'mcp-step-title', textContent: name + ' didn’t start' }),
      );
      body.appendChild(statusBox('Off', 'p-err', detail));
      var primary = null;
      if (canRetry) {
        primary = $el('button', { class: 'btn-primary', type: 'button', textContent: 'Try again' });
        primary.onclick = function () {
          runAction(step);
        };
      }
      footerWith(primary, 'Close', true);
    }

    function renderConnected() {
      var tools = Number(conn.tool_count) || 0;
      var tick = $el('span', { class: 'tick', 'aria-hidden': 'true', textContent: '✓' });
      var head = $el('span', {}, [
        $el('b', { textContent: name + ' is ready' }),
        tools > 0
          ? $el('span', { textContent: tools + ' tool' + (tools === 1 ? '' : 's') + ' available' })
          : null,
      ]);
      body.appendChild($el('div', { class: 'mcp-done' }, [tick, head]));
      body.appendChild(
        $el('p', {
          className: 'mcp-step-text',
          textContent:
            tools > 0 ? 'Type / in chat to use them.' : 'Type / in chat to use its tools.',
        }),
      );
      var doneBtn = $el('button', { class: 'btn-primary', type: 'button', textContent: 'Done' });
      doneBtn.onclick = finish;
      footer.appendChild($el('span', { class: 'grow' }));
      footer.appendChild(doneBtn);
      if (doneBtn.focus) doneBtn.focus();
    }

    // A small container for the secrets inputs, carried across renders so the user's typing is not lost.
    function buildSecretFields(step) {
      var holder = $el('div', { class: 'mcp-step-kv' });
      var names = String(step.detail || '')
        .split(',')
        .map(function (s) {
          return s.trim();
        })
        .filter(Boolean);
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
      notice = false;
      attempted = true;
      running = { key: step.key };
      if (step.key !== 'host') startHint();
      render();
      var chain = stepAction(step)
        .then(function (result) {
          running = null;
          if (result && result.error) {
            stopHint();
            if (result.declined) attempted = false; // declining the Windows prompt allowed nothing
            // A failed step can change what the backend wants next (a start the sandbox refused now needs Allow).
            // Re-read the row: if the user is sent to Allow or Secrets, say so quietly; otherwise show the failure.
            return refreshAndAdvance().then(function () {
              var now = steps[currentIndex(steps)];
              var userStep =
                now && (now.key === 'host' || now.key === 'review' || now.key === 'secrets');
              if (userStep && now.key !== step.key)
                notice = now.key === 'host' || now.key === 'review';
              else if (now)
                err = {
                  key: now.key,
                  detail: result.error,
                  declined: !!result.declined,
                  noDesktop: !!result.noDesktop,
                };
              render();
            });
          }
          return refreshAndAdvance().then(function () {
            var next = autoRunNext();
            if (!next) {
              stopHint();
              // The user dismissed during background work: the overlay is gone, so the Done
              // button never fires and onDone never refreshes the Settings MCP table.
              if (!overlay && typeof window._loadMcpConnections === 'function')
                window._loadMcpConnections();
            }
            return next;
          });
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
            if (!p.ok)
              return {
                error: errorText(p.data, 'Approved, but its packages could not be prepared.'),
              };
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
        if (holder)
          holder.children.forEach(function (field) {
            var input = field.children && field.children[1];
            if (input && input.getAttribute)
              values[input.getAttribute('data-secret')] = input.value || '';
          });
        return postJson(base + '/complete-secrets', { values: values }).then(function (r) {
          if (!r.ok || (r.data && r.data.ok === false))
            return { error: errorText(r.data, 'Could not save those values.') };
          return null;
        });
      }
      if (step.key === 'host') {
        var shell = window.gatorShell;
        if (!shell || typeof shell.requestHostConsent !== 'function') {
          return Promise.resolve({
            error: 'Requesting host access needs the AI Gator desktop app.',
            noDesktop: true,
          });
        }
        // The backend is the one that knows whether this shell has a consent channel. When it says there is none (the
        // shell attached to a backend started without the keys), the IPC has no handler and the invoke would reject
        // into a bare "Network error". Say what actually fixes it instead of asking.
        var row = latestRow || conn;
        if (row.launch && row.launch.host_consent_available === false) {
          return Promise.resolve({
            error:
              'AI Gator was started without its consent channel. Relaunch it from the desktop app and try again.',
            noChannel: true,
          });
        }
        return Promise.resolve(shell.requestHostConsent(conn.id)).then(function (res) {
          if (res && res.ok === false) {
            if (res.cancelled)
              return { error: 'Not allowed. Nothing was installed or started.', declined: true };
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
        var state = latestRow && latestRow.launch && latestRow.launch.state;
        if (state === 'connected') return null;
        if (state === 'failed' || state === 'disabled') {
          // Not on (a failed connect, a backend killed mid-start): connect it again, the same background connect
          // Prepare and Allow run, which turns it on and registers its tools. A health check would only ping it.
          return postJson(base + '/connect', {}).then(function (r) {
            if (!r.ok || (r.data && r.data.ok === false))
              return { error: errorText(r.data, 'The server did not start.') };
            return waitWhileConnecting().then(function () {
              var row = latestRow || {};
              var now = row.launch && row.launch.state;
              if (now === 'connected') return null;
              return {
                error:
                  row.connect_error ||
                  (row.launch && row.launch.reason) ||
                  'The server did not start.',
              };
            });
          });
        }
        return postJson(base + '/health', {}).then(function (r) {
          if (!r.ok || (r.data && r.data.ok === false))
            return { error: errorText(r.data, 'The server did not start.') };
          return null;
        });
      });
    }

    // A successful background connect rewrites the record without any connect_status, so success is never "healthy"
    // on the row; the backend's own launch state is the signal. Keep waiting only while it says "connecting", plus a
    // short grace while a just-approved server is still "disabled" (the connect worker has not marked it yet).
    var START_GRACE_TICKS = 10;
    function waitWhileConnecting() {
      return new Promise(function (resolve) {
        var tries = 0;
        var grace = 0;
        function tick() {
          fetch('/api/config/mcp')
            .then(function (r) {
              return r.json();
            })
            .then(function (data) {
              var row = ((data && data.connections) || []).find(function (c) {
                return c.id === conn.id;
              });
              latestRow = row || latestRow;
              if (!row) return resolve();
              var state = row.launch && row.launch.state;
              var waiting = state ? state === 'connecting' : row.connect_status === 'connecting';
              if (!waiting && state === 'disabled' && ++grace <= START_GRACE_TICKS) waiting = true;
              if (!waiting) return resolve();
              if (++tries > 400) return resolve();
              setTimeout(tick, 1500);
            })
            .catch(function () {
              resolve();
            });
        }
        tick();
      });
    }

    // Poll GET .../sandbox/prepare/{job} to done or failed. Polling goes on if the dialog was closed (setup keeps going
    // in the background); only render() is a no-op then. Updates the progress bar from the job's phase.
    function pollPrepare(base, job) {
      if (!job) return Promise.resolve({ error: 'No preparation job to wait on.' });
      var started = Date.now();
      var canceled = false;
      window._mcp_cancelJob = function () {
        canceled = true;
        return fetch(base + '/sandbox/prepare/' + encodeURIComponent(job) + '/cancel', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': _csrf() },
          body: '{}',
        })
          .then(function (r) {
            return r.ok ? r.json() : null;
          })
          .catch(function () {});
      };
      var PHASE_LABEL = {
        starting: 'Starting…',
        venv: 'Creating virtual environment…',
        install: 'Installing packages…',
        relabel: 'Getting it ready to run on your computer…',
        cancelled: 'Cancelled',
      };
      return new Promise(function (resolve) {
        var tries = 0;
        function tick() {
          if (canceled) return resolve({ error: 'Preparation was cancelled.' });
          fetch(base + '/sandbox/prepare/' + encodeURIComponent(job))
            .then(function (r) {
              // Jobs live in the backend's memory: a 404 means it restarted and this build is gone, not still running.
              if (r.status === 404)
                return {
                  state: 'failed',
                  error: 'Preparation stopped because AI Gator restarted.',
                };
              return r.json();
            })
            .then(function (data) {
              if (data && data.state === 'cancelled')
                return resolve({ error: 'Preparation was cancelled.' });
              if (data && data.state === 'done') return resolve(null);
              if (data && data.state === 'failed')
                return resolve({ error: data.error || 'Preparation failed.' });
              // Update progress bar and stage label from the job's phase
              if (data && data.progress && data.progress.phase) {
                var phase = data.progress.phase;
                var lbl = document.getElementById('_mcp_stage_label');
                var pill = document.getElementById('_mcp_stage_pill');
                var fill = document.getElementById('_mcp_prog_fill');
                if (lbl) lbl.textContent = PHASE_LABEL[phase] || phase;
                if (pill) {
                  pill.textContent = phase === 'cancelled' ? 'Stopped' : 'Working';
                  pill.className = 'pill p-idle chk';
                }
                if (fill) {
                  if (phase === 'venv') fill.style.width = '30%';
                  else if (phase === 'install') fill.style.width = '60%';
                  else if (phase === 'relabel') fill.style.width = '85%';
                  else if (phase === 'starting') fill.style.width = '5%';
                }
              }
              if (++tries > 900) {
                return resolve({
                  error:
                    'Preparation is taking longer than expected (' +
                    _elapsed(started) +
                    ' elapsed).',
                });
              }
              setTimeout(tick, 2000);
            })
            .catch(function () {
              if (++tries > 900)
                return resolve({
                  error:
                    'Preparation is taking longer than expected (' +
                    _elapsed(started) +
                    ' elapsed).',
                });
              setTimeout(tick, 2000);
            });
        }
        tick();
      });
    }

    function _elapsed(started) {
      var sec = Math.round((Date.now() - started) / 1000);
      if (sec < 60) return sec + 's';
      var min = Math.floor(sec / 60);
      var s = sec % 60;
      return min + 'm ' + s + 's';
    }

    function _csrf() {
      var el = document.querySelector('meta[name=csrf-token], input[name=_csrf_token]');
      return el ? el.content || el.value || '' : '';
    }

    // Re-read the row so the next render shows the backend's own `setup` (the only source of truth for progress).
    function refreshAndAdvance() {
      return fetch('/api/config/mcp')
        .then(function (r) {
          return r.json();
        })
        .then(function (data) {
          var row = ((data && data.connections) || []).find(function (c) {
            return c.id === conn.id;
          });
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
        return resp.json().then(function (data) {
          return { ok: resp.ok, data: data };
        });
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
    handle.whenIdle = function () {
      return inflight || Promise.resolve();
    };
    handle._render = render;
    handle._runAction = runAction;
    handle._setSteps = function (next) {
      steps = next;
      render();
    };
    return handle;
  }

  window.openMcpSetupStepper = openMcpSetupStepper;
})();
