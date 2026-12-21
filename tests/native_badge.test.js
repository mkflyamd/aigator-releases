// The native apps put their own unread counts in the window title; the rail badge reads those
// so it shows the same number the user sees in Slack and Teams.

const assert = require('assert');
const {
  slackBadgeFromTitle,
  teamsBadgeFromTitle,
  badgeDecisionForView,
  nativeBadgeScript,
} = require('../shell/native-badge.js');

// Slack: "N new item(s)" counts DMs and mentions. A bare "*" prefix means unread channels only.
assert.strictEqual(slackBadgeFromTitle('ext-amd-oracle (Channel) - AMD - 1 new item - Slack'), 1);
assert.strictEqual(slackBadgeFromTitle('Alice (DM) - AMD - 12 new items - Slack'), 12);
assert.strictEqual(slackBadgeFromTitle('* general (Channel) - AMD - Slack'), 0);
assert.strictEqual(slackBadgeFromTitle('general (Channel) - AMD - Slack'), 0);

// Slack not signed in / still loading: no opinion, so the rail keeps its last value.
assert.strictEqual(slackBadgeFromTitle(''), null);
assert.strictEqual(slackBadgeFromTitle('Slack | Sign in'), null);

// Teams: "(N) Chat | ... | Microsoft Teams" is the count. The same signed-in title without the
// "(N)" prefix is a real zero: Teams only adds the prefix while something is unread.
assert.strictEqual(teamsBadgeFromTitle('(6) Chat | Kulkarni, Mayuresh (You) | Microsoft Teams'), 6);
assert.strictEqual(teamsBadgeFromTitle('(4) Chat | NaN Doctor Skill | Microsoft Teams'), 4);
assert.strictEqual(teamsBadgeFromTitle('Chat | NaN Doctor Skill | Microsoft Teams'), 0);
assert.strictEqual(teamsBadgeFromTitle('Chat | Microsoft Teams'), 0);
assert.strictEqual(teamsBadgeFromTitle('Calendar | Microsoft Teams'), 0);

// A parsed positive count going to zero publishes 0, not null (null would bring back a stale
// fallback count).
assert.strictEqual(teamsBadgeFromTitle('(3) Chat | Alice | Microsoft Teams'), 3);
assert.strictEqual(teamsBadgeFromTitle('Chat | Alice | Microsoft Teams'), 0);

// Loading, signed-out and sign-in pages are not a zero: null so the chat-list count is used.
assert.strictEqual(teamsBadgeFromTitle(''), null);
assert.strictEqual(teamsBadgeFromTitle('Sign in to your account'), null);
assert.strictEqual(teamsBadgeFromTitle(undefined), null);
assert.strictEqual(teamsBadgeFromTitle('Microsoft Teams'), null);
assert.strictEqual(teamsBadgeFromTitle('Sign in | Microsoft Teams'), null);
assert.strictEqual(teamsBadgeFromTitle('Loading | Microsoft Teams'), null);

// The script the shell sends: an update for a live view, a clear for a missing, destroyed or
// unreadable one so a stale native count cannot outlive its view.
const liveView = (title) => ({ webContents: { isDestroyed: () => false, getTitle: () => title } });
assert.strictEqual(
  nativeBadgeScript(liveView('Chat | Alice | Microsoft Teams'), 'teams', teamsBadgeFromTitle),
  'if(typeof updateNativeBadge==="function"){updateNativeBadge("teams",0);}',
);
assert.strictEqual(
  nativeBadgeScript(liveView('Microsoft Teams'), 'teams', teamsBadgeFromTitle),
  'if(typeof updateNativeBadge==="function"){updateNativeBadge("teams",null);}',
);
const clear = (id) => `if(typeof clearNativeBadge==="function"){clearNativeBadge("${id}");}`;
assert.strictEqual(nativeBadgeScript(undefined, 'slack', slackBadgeFromTitle), clear('slack'));
assert.strictEqual(nativeBadgeScript(null, 'teams', teamsBadgeFromTitle), clear('teams'));
assert.strictEqual(
  nativeBadgeScript({ webContents: { isDestroyed: () => true } }, 'teams', teamsBadgeFromTitle),
  clear('teams'),
);
assert.strictEqual(
  nativeBadgeScript(
    {
      webContents: {
        isDestroyed: () => false,
        getTitle: () => {
          throw new Error('Object has been destroyed');
        },
      },
    },
    'slack',
    slackBadgeFromTitle,
  ),
  clear('slack'),
);

// The shell poller decides what to publish for one view. A present Slack page with no count is
// a real zero (signed out, or all read); a present Teams page with no count falls back to the
// chat list (null count, not a clear); a missing or destroyed view is cleared.
assert.deepStrictEqual(
  badgeDecisionForView(liveView('general (Channel) - AMD - Slack'), 'slack', slackBadgeFromTitle),
  { count: 0 },
);
assert.deepStrictEqual(
  badgeDecisionForView(liveView('Slack | Sign in'), 'slack', slackBadgeFromTitle),
  { count: 0 },
);
assert.deepStrictEqual(
  badgeDecisionForView(
    liveView('Alice (DM) - AMD - 3 new items - Slack'),
    'slack',
    slackBadgeFromTitle,
  ),
  { count: 3 },
);
assert.deepStrictEqual(
  badgeDecisionForView(liveView('Chat | Alice | Microsoft Teams'), 'teams', teamsBadgeFromTitle),
  { count: 0 },
);
assert.deepStrictEqual(
  badgeDecisionForView(liveView('Microsoft Teams'), 'teams', teamsBadgeFromTitle),
  { count: null },
);
assert.deepStrictEqual(badgeDecisionForView(undefined, 'slack', slackBadgeFromTitle), {
  clear: true,
});
assert.deepStrictEqual(
  badgeDecisionForView({ webContents: { isDestroyed: () => true } }, 'teams', teamsBadgeFromTitle),
  { clear: true },
);

// End-to-end through the script the shell sends: a signed-out Slack view after a number clears
// the badge to 0 (the app.js updateNativeBadge('slack', 0) path), not keeps the old number.
assert.strictEqual(
  nativeBadgeScript(liveView('Slack | Sign in'), 'slack', slackBadgeFromTitle),
  'if(typeof updateNativeBadge==="function"){updateNativeBadge("slack",0);}',
);

console.log('native badge title parsing ok');
