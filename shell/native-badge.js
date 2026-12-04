// Native Slack and Teams put their own unread counts in the window title. null means the
// title gives no opinion. Slack's title only ends in "- Slack" once signed in, so no count
// there is a real zero. Teams signed in is "<section> | ... | Microsoft Teams" with a leading
// "(N)" only while something is unread, so that title without a count is a real zero. The
// loading and signed-out pages are titled just "Microsoft Teams" or a sign-in title.

function slackBadgeFromTitle(title) {
  if (typeof title !== 'string' || !/ - Slack$/.test(title)) return null;
  const m = title.match(/(\d+) new items?\b/);
  return m ? parseInt(m[1], 10) : 0;
}

const TEAMS_NOT_SIGNED_IN = /^(?:\(\d+\)\s*)?(?:sign(?:ing)? in|loading|welcome)\b/i;

function teamsBadgeFromTitle(title) {
  if (typeof title !== 'string' || !/\S\s*\|\s*Microsoft Teams$/.test(title)) return null;
  if (TEAMS_NOT_SIGNED_IN.test(title)) return null;
  const m = title.match(/^\((\d+)\)/);
  return m ? parseInt(m[1], 10) : 0;
}

// The script the shell runs in the Gator view for one native app. A view that is missing,
// destroyed or unreadable clears that app's count so a stale number cannot outlive it.
function nativeBadgeScript(view, id, parse) {
  const name = JSON.stringify(id);
  try {
    if (view && view.webContents && !view.webContents.isDestroyed()) {
      const count = parse(view.webContents.getTitle());
      return `if(typeof updateNativeBadge==="function"){updateNativeBadge(${name},${count});}`;
    }
  } catch {
    // fall through to clearing
  }
  return `if(typeof clearNativeBadge==="function"){clearNativeBadge(${name});}`;
}

module.exports = { slackBadgeFromTitle, teamsBadgeFromTitle, nativeBadgeScript };
