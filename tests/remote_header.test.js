// Remote control in the header: what the eye, popover and banner say for each server state.
const assert = require('assert');
const { viewModel, minutesLeft } = require('../web/static/remote-header.js');

const HOUR = 3600;
const base = (over) => ({
  state: 'on',
  reason: null,
  channels: [
    { name: 'teams', enabled: true, armed: true, link: 'ok' },
    { name: 'slack', enabled: false, armed: false, link: 'checking' },
  ],
  armed_at: 1000,
  expires_at: 1000 + 12 * HOUR,
  now: 1000 + 30 * 60,
  needs_you: [],
  failed: [],
  held: [],
  activity: [],
  ...over,
});

assert.strictEqual(viewModel(null, 0), null);

// minutes, never seconds, and never zero
assert.strictEqual(minutesLeft(11 * HOUR + 33 * 60 + 20), '11 h 33 min');
assert.strictEqual(minutesLeft(42 * 60), '42 min');
assert.strictEqual(minutesLeft(5), '1 min');

// off
for (const state of [
  'off',
  'not_set_up',
  'replies_off',
  'replies_blocked_admin',
  'stopped_from_chat',
  'expired',
  'expiring',
]) {
  const vm = viewModel(
    base({
      state,
      armed_at: null,
      channels: [{ name: 'teams', enabled: true, armed: false }],
      reason: state === 'off' ? null : 'Some reason.',
    }),
    0,
  );
  assert.strictEqual(vm.key, 'off', state);
  assert.strictEqual(vm.eye, 'off');
  assert.strictEqual(vm.dot, '');
  assert.strictEqual(vm.tip, 'Gator off duty');
  assert.strictEqual(vm.banner, null);
  assert.deepStrictEqual(vm.channels, []);
}

// on
let vm = viewModel(base(), 0);
assert.strictEqual(vm.key, 'on');
assert.strictEqual(vm.eye, 'on');
assert.strictEqual(vm.dot, 'ok');
assert.strictEqual(vm.tip, 'Gator on watch');
assert.strictEqual(vm.awake, null);
assert.strictEqual(vm.left, '11 h 30 min left');
assert.strictEqual(vm.banner, null);
assert.deepStrictEqual(vm.channels[0], {
  label: 'Teams',
  sub: 'Your own chat',
  text: 'Connected',
  dot: 'ok',
});
assert.strictEqual(vm.channels[1].text, 'Off');
// Off is a choice: neutral dot. Amber stays for a channel that stopped or cannot connect.
assert.strictEqual(vm.channels[1].dot, '');
assert.strictEqual(
  viewModel(base({ channels: [{ name: 'teams', enabled: true, armed: false }] }), 0).channels[0]
    .dot,
  'wait',
);

// time passing on the page counts down without another fetch
assert.strictEqual(viewModel(base(), 60).left, '11 h 29 min left');

// low time: under an hour
vm = viewModel(base({ state: 'warn_1h', now: 1000 + 12 * HOUR - 42 * 60 }), 0);
assert.strictEqual(vm.key, 'low');
assert.strictEqual(vm.eye, 'warn');
assert.strictEqual(vm.dot, 'warn');
assert.strictEqual(vm.tip, 'Remote control: Needs attention, 42 min left');
assert.deepStrictEqual(vm.headline, ['wait', 'Turns off soon']);
assert.deepStrictEqual(vm.banner, {
  id: 'low',
  text: 'Remote control turns off in 42 min. Sessions stop when the time is up.',
  actions: ['restart'],
});
assert.strictEqual(
  viewModel(base({ state: 'warn_15m', now: 1000 + 12 * HOUR - 600 }), 0).key,
  'low',
);

// needs you
vm = viewModel(
  base({
    needs_you: [{ id: 'a', short: 'peer-1', name: 'Turn Issues', project: 'x', waited: 120 }],
  }),
  0,
);
assert.strictEqual(vm.key, 'needs');
assert.strictEqual(vm.tip, 'Remote control: Needs attention. A session needs you.');
assert.strictEqual(vm.banner, null);

// failed lane
vm = viewModel(
  base({ failed: [{ id: 'f1', short: 'peer-1', name: 'Turn Issues', project: 'x' }] }),
  0,
);
assert.strictEqual(vm.key, 'fail');
assert.strictEqual(vm.tip, 'Remote control: Needs attention. A session could not be woken.');
assert.strictEqual(vm.banner.id, 'fail:f1');
assert.strictEqual(
  vm.banner.text,
  'Remote control: Turn Issues could not be woken, so nothing sent to it arrives.',
);
assert.deepStrictEqual(vm.banner.actions, []);

// each row says what its own link is; "Connected" only after a poll that worked
const both = (teams, slack, over) =>
  base({
    channels: [
      { name: 'teams', enabled: true, armed: true, link: teams },
      { name: 'slack', enabled: true, armed: true, link: slack },
    ],
    ...over,
  });
const rows = (v) => v.channels.map((c) => [c.text, c.dot, !!c.signIn]);
assert.deepStrictEqual(rows(viewModel(both('ok', 'checking'), 0)), [
  ['Connected', 'ok', false],
  ['Connecting…', '', false],
]);
assert.deepStrictEqual(rows(viewModel(both('signed_out', 'unreachable'), 0)), [
  ['Signed out', 'wait', true],
  ['Can’t reach', 'wait', false],
]);

// on: one line says there is nothing else to do, naming only the channels that are on
vm = viewModel(both('ok', 'ok'), 0);
assert.strictEqual(vm.line, 'Nothing else to do. Send @gator/hi in Teams or Slack.');
assert.strictEqual(viewModel(base(), 0).line, 'Nothing else to do. Send @gator/hi in Teams.');
assert.strictEqual(vm.tip, 'Gator on watch');

// starting: nothing has answered yet, which is not a warning
vm = viewModel(both('checking', 'checking'), 0);
assert.strictEqual(vm.key, 'starting');
assert.deepStrictEqual(vm.headline, ['', 'Connecting…']);
assert.strictEqual(vm.tip, 'Remote control: Connecting');
assert.strictEqual(vm.eye, 'off');
assert.strictEqual(vm.dot, '');
assert.strictEqual(vm.line, null);
assert.strictEqual(vm.banner, null);

// one channel down, the other working
vm = viewModel(
  both('signed_out', 'ok', {
    state: 'connection_failed',
    reason: 'Teams is signed out. Slack still works.',
  }),
  0,
);
assert.strictEqual(vm.key, 'partial');
assert.deepStrictEqual(vm.headline, ['wait', 'On, Slack only']);
assert.strictEqual(vm.tip, 'Remote control: On, Slack only');
assert.strictEqual(vm.eye, 'warn');
assert.strictEqual(vm.line, 'Teams is signed out. It rejoins on its own once you sign in.');
assert.strictEqual(vm.banner.text, 'Remote control: Teams is signed out. Slack still works.');
vm = viewModel(
  both('ok', 'unreachable', { state: 'connection_failed', reason: 'Gator can’t reach Slack.' }),
  0,
);
assert.deepStrictEqual(vm.headline, ['wait', 'On, Teams only']);
assert.strictEqual(vm.line, 'Gator can’t reach Slack. It keeps trying.');

// every channel that is on is down
const offline = 'Messages from chat are not reaching this computer.';
vm = viewModel(
  both('signed_out', 'unreachable', { state: 'connection_failed', reason: offline }),
  0,
);
assert.strictEqual(vm.key, 'offline');
assert.deepStrictEqual(vm.headline, ['wait', 'Not connected']);
assert.strictEqual(vm.tip, 'Remote control: Not connected');
assert.strictEqual(vm.line, offline + ' Sign in below and it reconnects on its own.');
assert.strictEqual(vm.banner.text, 'Remote control: ' + offline);
vm = viewModel(
  both('unreachable', 'unreachable', { state: 'connection_failed', reason: offline }),
  0,
);
assert.strictEqual(vm.line, offline + ' Gator keeps trying.');

// a sign-in problem is never called a session that could not be woken
assert.ok(!/woken/.test(vm.tip + vm.headline[1] + vm.banner.text));

// not connected beats a failed session, which beats the rest
const lost = [{ id: 'f', short: 's', project: 'p' }];
assert.strictEqual(viewModel(both('signed_out', 'signed_out', { failed: lost }), 0).key, 'offline');
assert.strictEqual(viewModel(both('signed_out', 'ok', { failed: lost }), 0).key, 'fail');
// low time still ranks above a partial outage, although the server then says connection_failed
assert.strictEqual(
  viewModel(
    both('signed_out', 'ok', { state: 'connection_failed', now: 1000 + 12 * HOUR - 600 }),
    0,
  ).key,
  'low',
);

// held message: Send anyway first, Drop second
vm = viewModel(
  base({
    held: [
      {
        session_id: 'pty:1',
        short: 'budget',
        project: 'aigator-releases',
        preview: 'run the tests',
      },
    ],
  }),
  0,
);
assert.strictEqual(vm.key, 'held');
assert.strictEqual(vm.tip, 'Remote control: Needs attention. A message is held.');
assert.strictEqual(vm.banner.id, 'held:pty:1');
assert.strictEqual(
  vm.banner.text,
  'Held: ‘run the tests’ for aigator-releases. A half-written message is waiting in that session.',
);
assert.deepStrictEqual(vm.banner.actions, ['send', 'drop']);

// held beats failed beats needs beats low
const all = base({
  state: 'warn_1h',
  now: 1000 + 12 * HOUR - 600,
  needs_you: [{ id: 'a', short: 's', project: 'p', waited: 1 }],
  failed: [{ id: 'f', short: 's', project: 'p' }],
  held: [{ session_id: 'h', short: 's', project: 'p', preview: 'x' }],
});
assert.strictEqual(viewModel(all, 0).key, 'held');
assert.strictEqual(viewModel({ ...all, held: [] }, 0).key, 'fail');
assert.strictEqual(viewModel({ ...all, held: [], failed: [] }, 0).key, 'needs');
assert.strictEqual(viewModel({ ...all, held: [], failed: [], needs_you: [] }, 0).key, 'low');

// no banner while Remote control is off, even with a held or failed lane left over
for (const state of ['off', 'expired', 'stopped_from_chat']) {
  const stale = base({
    state,
    failed: [{ id: 'f', short: 's', project: 'p' }],
    held: [{ session_id: 'h', short: 's', project: 'p', preview: 'x' }],
  });
  assert.strictEqual(viewModel(stale, 0).banner, null, state);
  assert.strictEqual(viewModel(stale, 0).key, 'off', state);
}

// a dismissal only lasts while that same banner is showing
const { pruneDismissed } = require('../web/static/remote-header.js');
const dismissed = new Set(['held:a', 'low']);
pruneDismissed(
  dismissed,
  viewModel(base({ held: [{ session_id: 'a', short: 's', project: 'p', preview: 'x' }] }), 0),
);
assert.deepStrictEqual([...dismissed], ['held:a']);
pruneDismissed(dismissed, viewModel(base(), 0));
assert.deepStrictEqual([...dismissed], []);
dismissed.add('low');
pruneDismissed(dismissed, null);
assert.strictEqual(dismissed.size, 0);

// at most the last three activity lines
const lines = [1, 2, 3, 4].map((n) => ({ at: n, text: 'line ' + n }));
assert.strictEqual(viewModel(base({ activity: lines }), 0).activity.length, 3);
assert.strictEqual(viewModel(base({ state: 'off', activity: lines }), 0).activity.length, 0);

// the popover footer points at @gator/hi for the command list
const { HINT } = require('../web/static/remote-header.js');
assert.strictEqual(HINT.join(''), 'In Teams or Slack, send @gator/hi to see commands.');

console.log('remote_header ok');

// awake: shown only while live and the server says the computer is being held awake
vm = viewModel(base({ keep_awake_held: true }), 0);
assert.strictEqual(vm.tip, 'Gator on watch · Awake');
assert.deepStrictEqual(vm.awake, {
  label: 'This computer',
  sub: 'Won’t sleep while on',
  text: 'Awake',
  dot: 'ok',
});
vm = viewModel(base({ state: 'off', armed_at: null, keep_awake_held: true }), 0);
assert.strictEqual(vm.awake, null);
assert.strictEqual(vm.tip, 'Gator off duty');
