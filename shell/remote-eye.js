// Remote control eye in the shell toolbar: the rules main.js applies to what the toolbar page asks for.
// Kept free of Electron so tests can load it.

const STATUS_PATH = '/api/remote/status';
const MODULE_PATHS = ['/static/remote-header.js', '/static/remote-header.css'];

// The only backend calls the toolbar page may make, matched on exact method and path.
const ALLOWED_CALLS = new Set([
  'GET ' + STATUS_PATH,
  'POST /api/remote/arm',
  'POST /api/remote/disarm',
  'POST /api/remote/restart',
  'POST /api/remote/held/send-anyway',
  'POST /api/remote/held/cancel',
  'GET /api/remote/away',
  'GET /api/remote/away/idle',
  'POST /api/remote/away',
]);

const MAX_VIEW_PX = 900;
const MAX_ID_LEN = 200;
const MAX_DISMISSED = 20;
const MAX_AWAY_SESSIONS = 200;

function isAllowedCall(method, path) {
  return (
    typeof method === 'string' && typeof path === 'string' && ALLOWED_CALLS.has(method + ' ' + path)
  );
}

// A request from the toolbar page, reduced to what the backend route takes.
function cleanCall(req) {
  if (!req || typeof req !== 'object' || !isAllowedCall(req.method, req.path)) return null;
  if (req.path === '/api/remote/away' && req.method === 'POST') {
    const ids = req.body && req.body.session_ids;
    if (!Array.isArray(ids) || ids.length > MAX_AWAY_SESSIONS) return null;
    if (ids.some((id) => typeof id !== 'string' || !id || id.length > MAX_ID_LEN)) return null;
    return { method: req.method, path: req.path, body: { session_ids: ids } };
  }
  if (!req.path.includes('/held/')) return { method: req.method, path: req.path, body: {} };
  const id = req.body && req.body.session_id;
  if (typeof id !== 'string' || !id || id.length > MAX_ID_LEN) return null;
  return { method: req.method, path: req.path, body: { session_id: id } };
}

function pixels(value) {
  const n = Math.round(Number(value));
  return Number.isFinite(n) ? Math.min(MAX_VIEW_PX, Math.max(0, n)) : 0;
}

// The toolbar view holds the bar and the banner row, and grows to the popover's bottom edge while it is open.
// The app starts below the banner and the popover overlaps it.
function toolbarLayout(toolbarH, bannerH, popoverBottom) {
  const banner = pixels(bannerH);
  return {
    appY: toolbarH + banner,
    viewHeight: Math.max(toolbarH + banner, pixels(popoverBottom)),
  };
}

function cleanDismissed(ids) {
  if (!Array.isArray(ids)) return null;
  const out = [];
  for (const id of ids) {
    if (typeof id !== 'string' || !id || id.length > MAX_ID_LEN) return null;
    if (!out.includes(id)) out.push(id);
  }
  return out.length > MAX_DISMISSED ? null : out;
}

module.exports = {
  STATUS_PATH,
  MODULE_PATHS,
  ALLOWED_CALLS,
  isAllowedCall,
  cleanCall,
  pixels,
  toolbarLayout,
  cleanDismissed,
};
