// Bring-your-own-subscription models in Settings > AI Model: plan rows, the Add a model dialog,
// ChatGPT sign-in, GitHub Copilot setup, and removal. All text is set with textContent.
(function () {
  'use strict';

  const SUBS = '/api/config/subscriptions';
  const SIGN_IN = SUBS + '/chatgpt/sign-in';
  const INSTALL = SUBS + '/copilot/install';
  const COPILOT_SIGN_IN = SUBS + '/copilot/sign-in';
  const COPILOT_CHECK = SUBS + '/copilot/check';
  const COPILOT_SETTINGS = 'github.com/settings/copilot';
  const POLL_MS = 1500;
  const NOTICE_PENDING = 'byos.firstUseNotice.pending';
  const NOTICE_DISMISSED = 'byos.firstUseNotice.dismissed';
  const TITLES = { chatgpt: 'ChatGPT', copilot: 'GitHub Copilot' };
  const ICONS = { chatgpt: 'GPT', copilot: 'GH' };
  const PLAN_NAMES = { chatgpt: 'ChatGPT plan', copilot: 'GitHub Copilot plan' };
  const SIGNED_OUT_TEXT = 'Your ChatGPT sign-in ended. Sign in again to keep using this model.';
  const SIGN_IN_FAILED_TEXT = "Sign-in didn't finish.";
  const USAGE_URL = 'https://chatgpt.com/settings/usage';

  const PLAN_LABELS = { chatgpt: 'Using ChatGPT plan', copilot: 'Using GitHub Copilot plan' };
  // Short variants for narrow composers (#320, composer-top container query
  // in style.css) — the plan line never hides, only shortens.
  const SHORT_PLAN_LABELS = { chatgpt: 'ChatGPT plan', copilot: 'Copilot plan' };

  const view = {
    plans: [],
    copilot: null,
    activeId: null,
    flow: null,
    copilotWanted: false,
    copilotSignIn: null,
    checkingCopilot: false,
    stepsOpen: false,
    helpOpen: false,
    menu: null,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function chip(text, dotClass) {
    const node = el('span', 'byos-chip');
    node.appendChild(el('span', 'byos-dot ' + (dotClass || '')));
    node.appendChild(document.createTextNode(text));
    return node;
  }

  function button(text, className, onClick) {
    const node = el('button', className, text);
    node.type = 'button';
    node.addEventListener('click', onClick);
    return node;
  }

  function textLink(text, onClick) {
    return button(text, 'byos-link', onClick);
  }

  function fixLine(text, ...controls) {
    const line = el('div', 'byos-fix');
    if (text) line.appendChild(el('span', 'byos-txt', text));
    controls.forEach((control) => control && line.appendChild(control));
    return line;
  }

  function card(provider, active) {
    const node = el('div', 'llm-profile-card' + (active ? ' active' : ''));
    node.dataset.byosProvider = provider;
    node.appendChild(el('div', 'llm-card-icon', ICONS[provider]));
    node.appendChild(el('div', 'llm-card-body'));
    return node;
  }

  function header(node, name) {
    const head = el('div', 'llm-card-header');
    head.appendChild(el('span', 'llm-card-name', name));
    node.querySelector('.llm-card-body').appendChild(head);
    return head;
  }

  function planMeta(provider, email) {
    return el('div', 'llm-card-meta', PLAN_NAMES[provider] + (email ? ' · ' + email : ''));
  }

  function steps(copilot) {
    const items = copilot.install_steps || [];
    if (!items.length) return null;
    const box = el('div', 'byos-steps');
    const list = el('ol');
    items.forEach((step) => {
      const item = el('li', null, step.text);
      if (step.command) item.appendChild(el('code', null, step.command));
      list.appendChild(item);
    });
    box.appendChild(list);
    return box;
  }

  function planRow(plan, isActive) {
    if (view.flow && view.flow.planId === plan.id) return signInRow(plan);
    if (view.copilotSignIn && view.copilotSignIn.planId === plan.id) return copilotSignInRow(plan);
    const provider = plan.provider;
    const node = card(provider, isActive && (plan.state === 'signed_in' || plan.state === 'ready'));
    const head = header(node, TITLES[provider]);
    const body = node.querySelector('.llm-card-body');
    let activation = null;
    body.appendChild(planMeta(provider, provider === 'copilot' ? null : plan.email));
    if (provider === 'copilot' && (plan.state === 'ready' || plan.state === 'blocked'))
      body.appendChild(accountLine(plan));

    if (plan.state === 'signed_in' || plan.state === 'ready') {
      activation = isActive ? 'current' : 'offer';
      if (isActive) head.appendChild(el('span', 'llm-card-badge', 'Active'));
      else head.appendChild(chip('Ready', 'byos-dot-ok'));
    } else if (plan.state === 'blocked') {
      head.appendChild(chip('Blocked by GitHub', 'byos-dot-err'));
      body.appendChild(copilotBlockedHelp());
    } else if (plan.state === 'cannot_reach') {
      head.appendChild(chip("Can't reach ChatGPT", 'byos-dot-err'));
      body.appendChild(
        fixLine(
          "Couldn't reach ChatGPT; your sign-in is still saved.",
          button('Try again', 'btn-ghost btn-sm', () => refresh()),
        ),
      );
    } else if (plan.state === 'usage_limit') {
      head.appendChild(chip('Usage limit', 'byos-dot-warn'));
      body.appendChild(
        fixLine(
          "You've reached your ChatGPT plan limit for now. Requests still go through and may fail until it resets.",
          button('Manage usage', 'btn-ghost btn-sm', openUsage),
        ),
      );
    } else if (plan.state === 'not_eligible') {
      head.appendChild(chip('Not available on this plan', 'byos-dot-warn'));
      body.appendChild(
        fixLine(
          "This account isn't available on this plan; use an API key or another account.",
          button('Choose another model', 'btn-ghost btn-sm', openAddDialog),
        ),
      );
    } else if (plan.state === 'sign_in_required' && provider === 'copilot') {
      head.appendChild(chip('Sign in needed', 'byos-dot-warn'));
      body.appendChild(copilotSignInLine('Sign in to GitHub to use your Copilot plan.', plan.id));
    } else if (plan.state === 'sign_in_required') {
      head.appendChild(chip('Sign in needed', 'byos-dot-warn'));
      body.appendChild(
        fixLine(
          SIGNED_OUT_TEXT,
          button('Sign in', 'btn-primary btn-sm', () => startChatGptSignIn(plan.id)),
        ),
      );
    } else if (plan.state === 'signed_out') {
      head.appendChild(chip('Sign in needed', 'byos-dot-warn'));
      body.appendChild(
        copilotSignInLine(
          'Your GitHub Copilot sign-in ended. Sign in again to keep using this model.',
          plan.id,
        ),
      );
    } else if (plan.state === 'not_installed') {
      head.appendChild(copilotChip());
      body.appendChild(copilotHelperLine());
    }

    node.appendChild(actionsFor(plan.id, activation, () => openRemove(plan)));
    if (plan.state === 'not_installed') addSteps(node);
    return node;
  }

  function openUsage() {
    window.open(USAGE_URL, '_blank', 'noopener');
  }

  function updatePlanLabel() {
    const label = document.getElementById('model-plan-label');
    if (!label) return;
    const active = view.plans.find((plan) => plan.id === view.activeId);
    const text = active && PLAN_LABELS[active.provider];
    label.hidden = !text;
    if (!text) return;
    document.getElementById('model-plan-text').textContent = text;
    const shortText = document.getElementById('model-plan-text-short');
    if (shortText) shortText.textContent = SHORT_PLAN_LABELS[active.provider];
    document.getElementById('model-plan-usage').hidden = active.provider !== 'chatgpt';
  }

  function copilotChip() {
    const phase = view.install && view.install.phase;
    if (phase === 'installing') return chip('Installing…', 'byos-dot-warn');
    if (phase === 'failed') return chip("Couldn't install", 'byos-dot-err');
    if (phase === 'restart') return chip('Restart needed', 'byos-dot-warn');
    return chip('Helper needed', '');
  }

  function showStepsLink() {
    return textLink(view.stepsOpen ? 'Hide steps' : 'Show me how', () => {
      view.stepsOpen = !view.stepsOpen;
      render();
    });
  }

  function copilotHelperLine() {
    const wrap = el('div');
    const phase = view.install && view.install.phase;
    if (phase === 'installing') {
      wrap.appendChild(fixLine("Installing GitHub Copilot's helper…"));
    } else if (phase === 'failed') {
      wrap.appendChild(
        fixLine(
          "Couldn't install GitHub Copilot's helper.",
          button('Try again', 'btn-ghost btn-sm', installCopilot),
          showStepsLink(),
        ),
      );
    } else if (phase === 'restart') {
      wrap.appendChild(fixLine('Installed. Restart AI Gator to finish setting up GitHub Copilot.'));
    } else {
      const canInstall = view.copilot && view.copilot.can_install;
      wrap.appendChild(
        fixLine(
          'GitHub Copilot needs its official helper tool. Gator can install it.',
          canInstall ? button('Install', 'btn-primary btn-sm', installCopilot) : showStepsLink(),
        ),
      );
    }
    return wrap;
  }

  function addSteps(node) {
    const list = view.stepsOpen && view.copilot ? steps(view.copilot) : null;
    if (!list) return;
    node.classList.add('byos-with-steps');
    node.appendChild(list);
  }

  // activation: 'offer' or 'current' for a ready plan, nothing otherwise.
  function actionsFor(planId, activation, onRemove) {
    const actions = el('div', 'llm-card-actions');
    const menu = button('⋮', 'byos-kebab', (event) => {
      event.stopPropagation();
      const items = [];
      if (activation) {
        const disabled = activation === 'current';
        items.push({ label: 'Set as active', disabled, run: () => setActive(planId) });
      }
      items.push({ label: 'Remove', run: onRemove, danger: true });
      showMenu(menu, items);
    });
    menu.setAttribute('aria-haspopup', 'menu');
    menu.setAttribute('aria-label', 'More actions');
    actions.appendChild(menu);
    return actions;
  }

  function signInHelp() {
    const help = el('details', 'byos-help');
    help.open = view.helpOpen;
    help.addEventListener('toggle', () => {
      view.helpOpen = help.open;
    });
    help.appendChild(el('summary', null, 'Sign-in page showed an error?'));
    const list = el('dl');
    [
      [
        'A required permission is unavailable',
        "Free ChatGPT accounts can't share their plan. Use a Go, Plus, Pro or Business account.",
      ],
      [
        '3p_delegated_access_policy_denied',
        'Your ChatGPT workspace doesn\'t allow AI Gator yet. A global admin can allow it: admin.openai.com > Tenant settings > External access > AI Gator, set "Use ChatGPT plan" to Allowed. Not an admin? Send yours these steps and the request_id from the sign-in page.',
      ],
    ].forEach(([error, meaning]) => {
      list.appendChild(el('dt', null, error));
      list.appendChild(el('dd', null, meaning));
    });
    help.appendChild(list);
    return help;
  }

  function signInRow(plan) {
    const node = card('chatgpt', false);
    node.dataset.byosFlow = '1';
    const head = header(node, TITLES.chatgpt);
    const body = node.querySelector('.llm-card-body');
    const flow = view.flow;
    if (plan && plan.email) body.appendChild(planMeta('chatgpt', plan.email));
    if (flow.phase === 'waiting') {
      head.appendChild(chip('Waiting', ''));
      body.appendChild(
        fixLine(
          'Finish signing in in your browser.',
          button('Cancel', 'btn-ghost btn-sm', cancelSignIn),
        ),
      );
      body.appendChild(signInHelp());
    } else if (flow.phase === 'adding') {
      head.appendChild(chip('Setting up', ''));
    } else if (flow.phase === 'cannot-reach') {
      head.appendChild(chip("Can't reach ChatGPT", 'byos-dot-err'));
      body.appendChild(
        fixLine(
          "Couldn't reach ChatGPT; your sign-in is still saved.",
          button('Try again', 'btn-ghost btn-sm', () => addChatGpt(flow.attemptId)),
        ),
      );
    } else if (flow.phase === 'no-models') {
      head.appendChild(chip('Not available on this plan', 'byos-dot-warn'));
      body.appendChild(
        fixLine(
          "This account isn't available on this plan; use an API key or another account.",
          button('Choose another model', 'btn-ghost btn-sm', openAddDialog),
        ),
      );
    } else if (flow.phase === 'refused') {
      head.appendChild(chip('Sign in needed', 'byos-dot-err'));
      body.appendChild(fixLine("Gator can't store your sign-in securely on this computer."));
    } else {
      head.appendChild(chip('Sign in needed', 'byos-dot-warn'));
      body.appendChild(
        fixLine(
          SIGN_IN_FAILED_TEXT,
          button('Try again', 'btn-primary btn-sm', () => startChatGptSignIn()),
        ),
      );
      body.appendChild(signInHelp());
    }
    node.appendChild(el('div', 'llm-card-actions'));
    return node;
  }

  function copilotSetupRow() {
    const node = card('copilot', false);
    node.dataset.byosFlow = '1';
    const head = header(node, TITLES.copilot);
    head.appendChild(copilotChip());
    node.querySelector('.llm-card-body').appendChild(copilotHelperLine());
    // Same ⋮ menu as every other card (#319) — Remove (danger) dismisses the
    // setup row; it only clears the in-memory opt-in, never the CLI install.
    node.appendChild(
      actionsFor(null, null, () => {
        view.copilotWanted = false;
        render();
      }),
    );
    addSteps(node);
    return node;
  }

  function copilotSignInLine(text, planId) {
    return fixLine(
      text,
      button('Sign in with GitHub \u2192', 'btn-primary btn-sm', () => startCopilotSignIn(planId)),
    );
  }

  function accountLine(plan) {
    const line = fixLine(
      plan.email ? 'Signed in as ' + plan.email : 'Signed in',
      textLink('Use a different account', () => startCopilotSignIn(plan.id)),
    );
    line.className += ' byos-account';
    return line;
  }

  function copilotBlockedHelp() {
    const link = el('a', null, COPILOT_SETTINGS);
    link.href = 'https://' + COPILOT_SETTINGS;
    link.target = '_blank';
    link.rel = 'noopener';
    const own = el('dd');
    own.appendChild(document.createTextNode('Check it at '));
    own.appendChild(link);
    own.appendChild(document.createTextNode('.'));
    const ways = el('dl', 'byos-ways');
    ways.appendChild(el('dt', null, 'Your own plan'));
    ways.appendChild(own);
    ways.appendChild(el('dt', null, 'Company account'));
    ways.appendChild(
      el(
        'dd',
        null,
        'Ask a GitHub admin to allow Copilot CLI in your enterprise or organization Copilot policies, ' +
          'and to confirm you have a seat.',
      ),
    );
    const box = el('div', 'byos-blocked');
    box.appendChild(el('p', 'byos-lead', 'GitHub is blocking Copilot for this account.'));
    box.appendChild(ways);
    box.appendChild(
      fixLine(
        null,
        view.checkingCopilot
          ? busyButton('Checking', 'btn-ghost')
          : button('Check again', 'btn-ghost btn-sm', checkCopilot),
      ),
    );
    return box;
  }

  function busyButton(text, kind = 'btn-primary') {
    const node = button(text, kind + ' btn-sm', () => {});
    node.disabled = true;
    const dots = el('span', 'dots-anim', '...');
    dots.setAttribute('aria-hidden', 'true');
    node.appendChild(dots);
    return node;
  }

  // Same box the Microsoft 365 device sign-in uses.
  function codeBox(flow) {
    const box = el('div', 'device-code-box');
    box.appendChild(
      el('div', 'device-code-label', 'Open this address in your browser and enter the code:'),
    );
    const link = el('a', 'device-url', flow.url);
    link.href = flow.url;
    link.target = '_blank';
    link.rel = 'noopener';
    box.appendChild(link);
    box.appendChild(el('div', 'device-code-value', flow.code));
    box.appendChild(
      el(
        'div',
        'device-code-hint',
        "GitHub shows which account you're signed in to. Switch accounts there if it's the wrong one.",
      ),
    );
    return box;
  }

  function copilotSignInRow(plan) {
    const node = card('copilot', false);
    node.dataset.byosFlow = '1';
    const head = header(node, TITLES.copilot);
    const body = node.querySelector('.llm-card-body');
    const flow = view.copilotSignIn;
    const cancel = () => button('Cancel', 'btn-ghost btn-sm', cancelCopilotSignIn);
    if (plan) body.appendChild(planMeta('copilot'));
    if (flow.phase === 'starting') {
      head.appendChild(chip('Waiting', ''));
      body.appendChild(fixLine('', busyButton('Getting a code'), cancel()));
    } else if (flow.phase === 'waiting') {
      head.appendChild(chip('Waiting', ''));
      body.appendChild(fixLine('', busyButton('Waiting for GitHub'), cancel()));
      body.appendChild(codeBox(flow));
    } else if (flow.phase === 'adding') {
      head.appendChild(chip('Setting up', ''));
    } else {
      const adding = flow.phase === 'add-failed';
      if (adding) head.appendChild(chip("Couldn't add", 'byos-dot-warn'));
      else if (plan && plan.state === 'ready') head.appendChild(chip('Ready', 'byos-dot-ok'));
      else head.appendChild(chip('Sign in needed', 'byos-dot-warn'));
      body.appendChild(
        fixLine(
          adding ? "Couldn't add GitHub Copilot." : SIGN_IN_FAILED_TEXT,
          button('Try again', 'btn-primary btn-sm', () =>
            adding ? retryAddCopilot() : startCopilotSignIn(flow.planId),
          ),
          cancel(),
        ),
      );
    }
    node.appendChild(
      plan ? actionsFor(plan.id, null, () => openRemove(plan)) : el('div', 'llm-card-actions'),
    );
    return node;
  }

  function startCopilotSignIn(planId) {
    closeDialog();
    const flow = { phase: 'starting', planId: planId || null, attemptId: null };
    view.copilotSignIn = flow;
    render();
    fetch(COPILOT_SIGN_IN, { method: 'POST' })
      .then(async (res) => {
        if (!res.ok) throw new Error('start');
        flow.attemptId = (await res.json()).attempt_id;
        if (view.copilotSignIn === flow) pollCopilotSignIn(flow);
        else stopCopilotSignIn(flow.attemptId);
      })
      .catch(() => {
        if (view.copilotSignIn !== flow) return;
        flow.phase = 'failed';
        render();
      });
  }

  function pollCopilotSignIn(flow) {
    setTimeout(async () => {
      if (view.copilotSignIn !== flow) return;
      let body;
      try {
        const res = await fetch(COPILOT_SIGN_IN + '/' + flow.attemptId);
        if (!res.ok) throw new Error('poll');
        body = await res.json();
      } catch {
        body = { state: 'failed' };
      }
      if (view.copilotSignIn !== flow) return;
      if (body.state === 'waiting') {
        if (body.code && body.code !== flow.code) {
          Object.assign(flow, { phase: 'waiting', url: body.url, code: body.code });
          render();
        }
        return pollCopilotSignIn(flow);
      }
      if (body.state === 'signed_in') return finishCopilotSignIn(flow);
      if (body.state === 'cancelled') view.copilotSignIn = null;
      else flow.phase = 'failed';
      render();
    }, POLL_MS);
  }

  async function finishCopilotSignIn(flow) {
    if (!flow.planId) return addCopilot();
    view.copilotSignIn = null;
    await window.loadLlmProfiles();
  }

  function stopCopilotSignIn(attemptId) {
    return fetch(COPILOT_SIGN_IN + '/' + attemptId + '/cancel', { method: 'POST' }).catch(() => {});
  }

  async function cancelCopilotSignIn() {
    const flow = view.copilotSignIn;
    view.copilotSignIn = null;
    view.copilotWanted = false;
    render();
    if (flow && flow.attemptId) await stopCopilotSignIn(flow.attemptId);
  }

  async function checkCopilot() {
    view.checkingCopilot = true;
    render();
    await fetch(COPILOT_CHECK, { method: 'POST' }).catch(() => {});
    view.checkingCopilot = false;
    await window.loadLlmProfiles();
    await refresh();
  }

  function copilotNextStep() {
    const state = view.copilot && view.copilot.state;
    if (state === 'ready' || state === 'blocked') addCopilot();
    else if (state === 'sign_in_required' || state === 'signed_out') startCopilotSignIn();
  }

  async function retryAddCopilot() {
    view.copilotSignIn = null;
    await refresh();
    copilotNextStep();
  }

  function noticeStrip() {
    const strip = el('div', 'byos-notice');
    const text = el('div');
    text.appendChild(el('b', null, "You're using your ChatGPT plan"));
    text.appendChild(el('p', null, 'Requests use your ChatGPT usage limits, not API billing.'));
    strip.appendChild(text);
    strip.appendChild(
      button('Got it', 'btn-ghost btn-sm', () => {
        localStorage.setItem(NOTICE_PENDING, '');
        localStorage.setItem(NOTICE_DISMISSED, '1');
        render();
      }),
    );
    return strip;
  }

  function noticeDue() {
    return (
      localStorage.getItem(NOTICE_PENDING) === '1' && localStorage.getItem(NOTICE_DISMISSED) !== '1'
    );
  }

  function flowOnPlan() {
    return Boolean(
      view.flow && view.flow.planId && view.plans.some((plan) => plan.id === view.flow.planId),
    );
  }

  function setFlow(fields) {
    view.flow = Object.assign({ planId: view.flow ? view.flow.planId : null }, fields);
  }

  function render() {
    const box = document.getElementById('byos-model-rows');
    if (!box) return;
    box.replaceChildren();
    const usingChatGpt = view.plans.some(
      (plan) => plan.provider === 'chatgpt' && plan.id === view.activeId,
    );
    if (usingChatGpt && noticeDue()) box.appendChild(noticeStrip());
    if (view.flow && !flowOnPlan()) box.appendChild(signInRow(null));
    view.plans.forEach((plan) => box.appendChild(planRow(plan, plan.id === view.activeId)));
    const signIn = view.copilotSignIn;
    const needsHelper = !view.copilot || view.copilot.state === 'not_installed' || view.install;
    if (signIn && !view.plans.some((plan) => plan.id === signIn.planId)) {
      box.appendChild(copilotSignInRow(null));
    } else if (
      view.copilotWanted &&
      needsHelper &&
      !view.plans.some((plan) => plan.provider === 'copilot')
    ) {
      box.appendChild(copilotSetupRow());
    }
  }

  let recheckTimer = null;

  async function refresh(activeId) {
    if (activeId !== undefined) view.activeId = activeId;
    try {
      const res = await fetch(SUBS);
      if (res.ok) {
        const data = await res.json();
        view.plans = data.profiles || [];
        view.copilot = data.copilot || null;
      }
    } catch {
      /* keep the last known rows */
    }
    render();
    updatePlanLabel();
    clearTimeout(recheckTimer);
    if (drawerOpen() && view.plans.some((plan) => plan.checking)) {
      recheckTimer = setTimeout(() => {
        if (drawerOpen()) refresh();
      }, POLL_MS);
    }
  }

  function drawerOpen() {
    const drawer = document.getElementById('settings-drawer');
    return !!drawer && !drawer.classList.contains('hidden');
  }

  function startChatGptSignIn(planId) {
    closeDialog();
    const existing = view.plans.find(
      (plan) => plan.provider === 'chatgpt' && plan.state === 'sign_in_required',
    );
    const target = typeof planId === 'string' ? planId : existing ? existing.id : null;
    view.flow = { phase: 'waiting', attemptId: null, planId: target };
    render();
    fetch(SIGN_IN, { method: 'POST' })
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          setFlow({ phase: res.status === 409 ? 'refused' : 'sign-in-needed' });
          render();
          return;
        }
        view.flow.attemptId = body.attempt_id;
        pollSignIn(body.attempt_id);
      })
      .catch(() => {
        setFlow({ phase: 'cannot-reach' });
        render();
      });
  }

  function pollSignIn(attemptId) {
    setTimeout(async () => {
      if (!view.flow || view.flow.attemptId !== attemptId) return;
      let body;
      try {
        const res = await fetch(SIGN_IN + '/' + attemptId);
        if (!res.ok) throw new Error('poll');
        body = await res.json();
      } catch {
        setFlow({ phase: 'sign-in-needed' });
        render();
        return;
      }
      if (body.state === 'waiting') return pollSignIn(attemptId);
      if (body.state === 'signed_in') return addChatGpt(attemptId);
      if (body.state === 'cancelled') view.flow = null;
      else if (body.state === 'refused') setFlow({ phase: 'refused' });
      else setFlow({ phase: 'sign-in-needed' });
      render();
    }, POLL_MS);
  }

  async function addChatGpt(attemptId) {
    setFlow({ phase: 'adding', attemptId });
    render();
    let res;
    try {
      res = await fetch(SUBS, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider: 'chatgpt', attempt_id: attemptId }),
      });
    } catch {
      setFlow({ phase: 'cannot-reach', attemptId });
      render();
      return;
    }
    if (res.ok) {
      view.flow = null;
      localStorage.setItem(NOTICE_PENDING, '1');
      await window.loadLlmProfiles();
      return;
    }
    const body = await res.json().catch(() => ({}));
    const detail = String(body.detail || '');
    let phase = 'sign-in-needed';
    if (res.status === 502) phase = 'cannot-reach';
    else if (detail.includes('lists no models')) phase = 'no-models';
    setFlow({ phase, attemptId });
    render();
  }

  async function cancelSignIn() {
    const attemptId = view.flow && view.flow.attemptId;
    view.flow = null;
    render();
    if (attemptId)
      await fetch(SIGN_IN + '/' + attemptId + '/cancel', { method: 'POST' }).catch(() => {});
  }

  async function setActive(planId) {
    closeMenu();
    await fetch('/api/config/llm/profiles/' + planId + '/activate', { method: 'POST' }).catch(
      () => {},
    );
    await window.loadLlmProfiles();
  }

  function openOverlay(labelId, panel, returnTo) {
    closeDialog();
    const overlay = el('div', 'byos-overlay');
    overlay.id = 'byos-overlay';
    overlay.returnTo = returnTo;
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'true');
    panel.setAttribute('aria-labelledby', labelId);
    overlay.appendChild(panel);
    overlay.addEventListener('click', (event) => {
      if (event.target === overlay) dismissDialog();
    });
    document.body.appendChild(overlay);
    const first = panel.querySelector('button, input');
    if (first) first.focus();
  }

  function closeDialog() {
    const overlay = document.getElementById('byos-overlay');
    if (overlay) overlay.remove();
  }

  // Closed without a choice: focus goes back to what opened it.
  function dismissDialog() {
    const overlay = document.getElementById('byos-overlay');
    closeDialog();
    const back = overlay && overlay.returnTo && document.getElementById(overlay.returnTo);
    if (back) back.focus();
  }

  function trapTab(event) {
    const overlay = document.getElementById('byos-overlay');
    if (!overlay) return;
    const items = [...overlay.querySelectorAll('button, input')];
    if (!items.length) return;
    event.preventDefault();
    const at = items.indexOf(document.activeElement);
    const next = event.shiftKey ? (at <= 0 ? items.length - 1 : at - 1) : (at + 1) % items.length;
    items[next].focus();
  }

  function focusFlowRow() {
    const rows = document.getElementById('byos-model-rows');
    const row =
      rows && [...rows.querySelectorAll('.llm-profile-card')].find((node) => node.dataset.byosFlow);
    const control = row && row.querySelector('button');
    (control || document.getElementById('llm-add-profile-btn'))?.focus();
  }

  function planChoice(provider, title, detail, onClick) {
    const node = button(undefined, 'byos-plan', onClick);
    const icon = el('span', 'llm-card-icon', ICONS[provider]);
    icon.setAttribute('aria-hidden', 'true');
    const words = el('span', 'byos-plan-text');
    words.appendChild(el('b', null, title));
    words.appendChild(el('small', null, detail));
    const chevron = el('span', 'byos-go', '›');
    chevron.setAttribute('aria-hidden', 'true');
    node.append(icon, words, chevron);
    return node;
  }

  function openAddDialog() {
    const panel = el('div', 'byos-smodal');
    const title = el('div', 'byos-dlg-title', 'Add a model');
    title.id = 'byos-add-title';
    const primary = el('div', 'byos-primary');
    primary.appendChild(el('h3', null, 'I have an API key'));
    primary.appendChild(
      el(
        'p',
        null,
        'Paste a key from OpenAI, Anthropic, Gemini or your gateway. You can add a local model here too.',
      ),
    );
    primary.appendChild(
      button('Add API key', 'btn-primary', () => {
        closeDialog();
        if (typeof showLlmProfileForm === 'function') showLlmProfileForm();
      }),
    );
    const chatgpt = planChoice(
      'chatgpt',
      'Continue with ChatGPT',
      'Needs ChatGPT Go, Plus, Pro or Business.',
      () => {
        startChatGptSignIn();
        focusFlowRow();
      },
    );
    const copilot = planChoice(
      'copilot',
      'Continue with GitHub Copilot',
      'Uses your GitHub Copilot plan.',
      continueWithCopilot,
    );
    const note = el(
      'p',
      'byos-note',
      "Sign-in happens on OpenAI's page or in GitHub's own tool. Gator never sees your password.",
    );
    // Close is last in the DOM so the dialog opens on Add API key; CSS puts it top right.
    const close = button('×', 'byos-x', dismissDialog);
    close.setAttribute('aria-label', 'Close');
    panel.append(
      title,
      primary,
      el('div', 'byos-or', 'Or use a plan you already pay for'),
      chatgpt,
      copilot,
      note,
      close,
    );
    openOverlay('byos-add-title', panel, 'llm-add-profile-btn');
  }

  async function continueWithCopilot() {
    closeDialog();
    view.copilotWanted = true;
    if (!view.copilot || view.copilot.state === 'not_installed') await refresh();
    copilotNextStep();
    focusFlowRow();
  }

  async function addCopilot() {
    view.copilotSignIn = { phase: 'adding', planId: null };
    render();
    const res = await fetch(SUBS, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: 'copilot' }),
    }).catch(() => null);
    if (res && res.ok) {
      view.copilotWanted = false;
      view.copilotSignIn = null;
      await window.loadLlmProfiles();
      return;
    }
    view.copilotSignIn = { phase: 'add-failed', planId: null };
    await refresh();
  }

  async function installCopilot() {
    view.install = { phase: 'installing' };
    render();
    let res = null;
    try {
      res = await fetch(INSTALL, { method: 'POST' });
    } catch {
      res = null;
    }
    if (res && res.status === 409) {
      view.install = null;
      await refresh();
      return;
    }
    if (!res || !res.ok) {
      view.install = { phase: 'failed' };
      render();
      return;
    }
    const body = await res.json().catch(() => ({}));
    pollInstall(body.attempt_id);
  }

  function pollInstall(attemptId) {
    setTimeout(async () => {
      let body;
      try {
        const res = await fetch(INSTALL + '/' + attemptId);
        if (!res.ok) throw new Error('poll');
        body = await res.json();
      } catch {
        view.install = { phase: 'failed' };
        render();
        return;
      }
      if (body.state === 'installing') return pollInstall(attemptId);
      if (body.state === 'installed') {
        view.install = null;
        await refresh();
        if (view.copilotWanted) copilotNextStep();
        return;
      }
      view.install = body.state === 'needs_restart' ? { phase: 'restart' } : { phase: 'failed' };
      render();
    }, POLL_MS);
  }

  function openRemove(plan) {
    const isChatGpt = plan.provider === 'chatgpt';
    const name = TITLES[plan.provider];
    const panel = el('div', 'byos-smodal');
    const title = el('h2', null, isChatGpt ? 'Remove ChatGPT account?' : 'Remove ' + name + '?');
    title.id = 'byos-remove-title';
    panel.appendChild(title);
    panel.appendChild(
      el(
        'p',
        null,
        isChatGpt
          ? 'Gator forgets this account on this computer.'
          : 'Gator forgets this plan on this computer.',
      ),
    );
    let signOut = null;
    if (isChatGpt) {
      const label = el('label');
      signOut = el('input');
      signOut.type = 'checkbox';
      label.appendChild(signOut);
      label.appendChild(document.createTextNode('Also sign me out of ChatGPT'));
      panel.appendChild(label);
    }
    const acts = el('div', 'byos-acts');
    acts.appendChild(button('Cancel', 'btn-ghost', dismissDialog));
    acts.appendChild(
      button('Remove', 'byos-btn-danger', () => removePlan(plan.id, signOut && signOut.checked)),
    );
    panel.appendChild(acts);
    openOverlay('byos-remove-title', panel);
  }

  async function removePlan(planId, signOut) {
    closeDialog();
    let body = {};
    try {
      const res = await fetch(SUBS + '/' + planId + '?sign_out=' + (signOut ? 'true' : 'false'), {
        method: 'DELETE',
      });
      body = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(String(body.detail || 'Could not remove this plan.'));
        return;
      }
    } catch {
      showToast('Could not remove this plan.');
      return;
    }
    if (body.signed_out === false)
      showToast("Removed. Couldn't confirm sign-out; check ChatGPT settings.");
    await window.loadLlmProfiles();
  }

  function showMenu(anchor, items) {
    closeMenu();
    const menu = el('div', 'byos-menu');
    menu.setAttribute('role', 'menu');
    items.forEach((item) => {
      const entry = button(item.label, 'byos-menu-item', (event) => {
        event.stopPropagation();
        if (item.disabled) return;
        closeMenu();
        item.run();
      });
      if (item.disabled) entry.setAttribute('aria-disabled', 'true');
      if (item.title) entry.title = item.title;
      if (item.danger) entry.classList.add('byos-menu-item-danger');
      entry.setAttribute('role', 'menuitem');
      menu.appendChild(entry);
    });
    const rect = anchor.getBoundingClientRect();
    menu.style.top = rect.bottom + 4 + 'px';
    menu.style.right = Math.max(8, window.innerWidth - rect.right) + 'px';
    document.body.appendChild(menu);
    view.menu = menu;
    document.addEventListener('click', closeMenu, { once: true });
  }

  function closeMenu() {
    if (view.menu) view.menu.remove();
    view.menu = null;
  }

  function showToast(message) {
    const toast = el('div', 'byos-toast', message);
    toast.setAttribute('role', 'status');
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), 6000);
  }

  window.byosRefresh = refresh;
  window.byosMenu = showMenu;
  document.getElementById('model-plan-usage')?.addEventListener('click', openUsage);
  document.getElementById('llm-add-profile-btn')?.addEventListener('click', openAddDialog);
  window.addEventListener(
    'keydown',
    (event) => {
      if (event.key === 'Tab') return trapTab(event);
      if (event.key !== 'Escape') return;
      if (view.menu) {
        event.stopPropagation();
        closeMenu();
      } else if (document.getElementById('byos-overlay')) {
        event.stopPropagation();
        dismissDialog();
      }
    },
    true,
  );
})();
