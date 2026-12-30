const { contextBridge, ipcRenderer } = require('electron');

// Exposed into the Gator web UI. The shell tiles Gator + one external app
// (Slack or Teams) side by side. third-pane.js calls show*/hide* to toggle
// the active external pane.
contextBridge.exposeInMainWorld('gatorShell', {
  isShell: true,
  platform: process.platform,
  ...(process.env.AIGATOR_PANE_TRACE === '1'
    ? { paneTraceClick: (app) => ipcRenderer.send('pane-trace:click', app, Date.now()) }
    : {}),
  switchPane: (to, seq) => ipcRenderer.invoke('pane:switch', to, seq),

  // ── Slack (backwards-compatible — existing callers unchanged) ──────
  showSlack: () => ipcRenderer.invoke('external-pane:show', 'slack'),
  hideSlack: () => ipcRenderer.invoke('slack-pane:hide'),
  adjustSlackWidth: (delta) => ipcRenderer.invoke('slack-pane:adjust-width', delta),
  setSlackWidth: (width) => ipcRenderer.invoke('slack-pane:set-width', width),
  getSlackWidth: () => ipcRenderer.invoke('slack-pane:get-width'),
  navigateSlackPin: (pinId) => ipcRenderer.invoke('slack-pane:navigate-pin', pinId),

  // ── Teams ──────────────────────────────────────────────────────────
  showTeams: () => ipcRenderer.invoke('external-pane:show', 'teams'),
  hideTeams: () => ipcRenderer.invoke('external-pane:hide', 'teams'),
  adjustTeamsWidth: (delta) => ipcRenderer.invoke('external-pane:adjust-width', 'teams', delta),
  setTeamsWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'teams', width),
  getTeamsWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateTeamsPin: (threadId) => ipcRenderer.invoke('teams-pane:navigate-pin', threadId),

  // ── Outlook (OWA) ───────────────────────────────────────────────────
  showOutlook: () => ipcRenderer.invoke('external-pane:show', 'outlook'),
  hideOutlook: () => ipcRenderer.invoke('external-pane:hide', 'outlook'),
  adjustOutlookWidth: (delta) => ipcRenderer.invoke('external-pane:adjust-width', 'outlook', delta),
  setOutlookWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'outlook', width),
  getOutlookWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateOutlookPin: (convId) => ipcRenderer.invoke('outlook-pane:navigate-pin', convId),
  openOutlookDraft: (url) => ipcRenderer.invoke('outlook-pane:open-draft', url),
  openOutlookCompose: (url) => ipcRenderer.invoke('outlook-pane:open-compose-window', url),
  onOutlookComposeClosed: (callback) => {
    const listener = (_event, url) => callback(url);
    ipcRenderer.on('outlook-pane:compose-closed', listener);
    return () => ipcRenderer.removeListener('outlook-pane:compose-closed', listener);
  },
  popOutTerminal: (sessionId, label) => ipcRenderer.invoke('terminal:pop-out', sessionId, label),
  closeTerminalPopout: (sessionId) => ipcRenderer.invoke('terminal:close-pop-out', sessionId),
  onTerminalPopoutClosed: (cb) =>
    ipcRenderer.on('terminal:popout-closed', (_e, sessionId) => cb(sessionId)),

  // ── OneDrive ────────────────────────────────────────────────────────
  showOneDrive: () => ipcRenderer.invoke('external-pane:show', 'onedrive'),
  hideOneDrive: () => ipcRenderer.invoke('external-pane:hide', 'onedrive'),
  adjustOneDriveWidth: (delta) =>
    ipcRenderer.invoke('external-pane:adjust-width', 'onedrive', delta),
  setOneDriveWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'onedrive', width),
  getOneDriveWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateOneDrivePin: (webUrl) => ipcRenderer.invoke('onedrive-pane:navigate-pin', webUrl),

  // ── OneNote ─────────────────────────────────────────────────────────
  showOneNote: () => ipcRenderer.invoke('external-pane:show', 'onenote'),
  hideOneNote: () => ipcRenderer.invoke('external-pane:hide', 'onenote'),
  adjustOneNoteWidth: (delta) => ipcRenderer.invoke('external-pane:adjust-width', 'onenote', delta),
  setOneNoteWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'onenote', width),
  getOneNoteWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateOneNotePin: (webUrl) => ipcRenderer.invoke('onenote-pane:navigate-pin', webUrl),

  // ── Confluence ──────────────────────────────────────────────────────
  showConfluence: () => ipcRenderer.invoke('external-pane:show', 'confluence'),
  hideConfluence: () => ipcRenderer.invoke('external-pane:hide', 'confluence'),
  adjustConfluenceWidth: (delta) =>
    ipcRenderer.invoke('external-pane:adjust-width', 'confluence', delta),
  setConfluenceWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'confluence', width),
  getConfluenceWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateConfluencePin: (webUrl) => ipcRenderer.invoke('confluence-pane:navigate-pin', webUrl),

  // ── Jira ────────────────────────────────────────────────────────────
  showJira: () => ipcRenderer.invoke('external-pane:show', 'jira'),
  hideJira: () => ipcRenderer.invoke('external-pane:hide', 'jira'),
  adjustJiraWidth: (delta) => ipcRenderer.invoke('external-pane:adjust-width', 'jira', delta),
  setJiraWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'jira', width),
  getJiraWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateJiraPin: (webUrl) => ipcRenderer.invoke('jira-pane:navigate-pin', webUrl),

  // ── GitHub ──────────────────────────────────────────────────────────
  showGitHub: () => ipcRenderer.invoke('external-pane:show', 'github'),
  hideGitHub: () => ipcRenderer.invoke('external-pane:hide', 'github'),
  refreshGitHub: (baseUrl) => ipcRenderer.invoke('github-pane:refresh', baseUrl),
  adjustGitHubWidth: (delta) => ipcRenderer.invoke('external-pane:adjust-width', 'github', delta),
  setGitHubWidth: (width) => ipcRenderer.invoke('external-pane:set-width', 'github', width),
  getGitHubWidth: () => ipcRenderer.invoke('external-pane:get-width'),
  navigateGitHubPin: (webUrl) => ipcRenderer.invoke('github-pane:navigate-pin', webUrl),

  // ── Gator show/hide (used by dock-click-while-hidden fix) ──────────
  showGator: () => ipcRenderer.invoke('gator-pane:show'),
  hideGator: () => ipcRenderer.invoke('gator-pane:hide'),

  // ── Generic custom app panes ───────────────────────────────────────
  // show/hide/navigate for any custom app by id (e.g. 'custom-gmail').
  showCustomApp: (id) => ipcRenderer.invoke('external-pane:show', id),
  getSearchEngine: () => ipcRenderer.invoke('search-engine:get'),
  setSearchEngine: (id) => ipcRenderer.invoke('search-engine:set', id),
  hideCustomApp: (id) => ipcRenderer.invoke('external-pane:hide', id),
  createCustomApp: (appConfig) => ipcRenderer.invoke('custom-app:create', appConfig),
  customAppSetHidden: (id, hidden) => ipcRenderer.invoke('custom-app:set-hidden', id, hidden),
  customAppRenamed: (id, name) => ipcRenderer.invoke('custom-app:renamed', id, name),
  customAppClearData: (id) => ipcRenderer.invoke('custom-app:clear-data', id),
  customAppTeardown: (id) => ipcRenderer.invoke('custom-app:teardown', id),
  customAppOpenRename: (id) => ipcRenderer.send('custom-app:open-rename', id),
  onCustomAppStar: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('custom-app:star-event', listener);
    return () => ipcRenderer.removeListener('custom-app:star-event', listener);
  },

  // Debug/introspection: which external app is currently the active tile.
  getActiveApp: () => ipcRenderer.invoke('shell:get-active-app'),

  // Per-app webview sign-in status (cookie presence in the persist:* partition).
  // Used by the Settings > Apps dashboard. Returns { signedIn: bool|null }.
  nativeAppWebStatus: (appName) => ipcRenderer.invoke('native-app:web-status', appName),

  // Open the Slack OAuth sign-in in a separate popup window that shares the
  // persist:slack session (reuses the pane's workspace cookie → skips the
  // Enterprise-Grid workspace picker, goes straight to consent). Returns
  // { ok: bool, error? }. Browser mode falls back to window.open().
  slackOAuthOpen: (url) => ipcRenderer.invoke('slack-oauth:open', url),

  // Open a second Gator window at the given URL (e.g. for a different project
  // in the coding agent). Browser mode falls back to window.open().
  openGatorWindow: (url) => ipcRenderer.invoke('gator-window:open', url),

  // Restore the persisted tile width on startup (saved on drag-end).
  restoreExtTileWidth: (width) => ipcRenderer.invoke('external-pane:set-width', null, width),

  // Window controls (for custom title bar — native title bar is hidden).
  // Used by the Gator topbar when no external app is active (the toolbar
  // view has its own controls for when an external app is shown).
  winMinimize: () => ipcRenderer.invoke('win:minimize'),
  winMaximizeToggle: () => ipcRenderer.invoke('win:maximize-toggle'),
  winClose: () => ipcRenderer.invoke('win:close'),
  winIsMaximized: () => ipcRenderer.invoke('win:is-maximized'),

  // Manual window dragging (native -webkit-app-region drag is unreliable
  // with multiple attached WebContentsViews — see shell/main.js).
  winDragStart: (screenX, screenY) => ipcRenderer.send('win:drag-start', { screenX, screenY }),
  winDragMove: (screenX, screenY) => ipcRenderer.send('win:drag-move', { screenX, screenY }),
  winDragEnd: () => ipcRenderer.send('win:drag-end'),

  // Theme — notify the shell so it can forward to the toolbar view (which
  // can't read the Gator renderer's ThemeManager or localStorage).
  setTheme: (choice) => ipcRenderer.invoke('shell:set-theme', choice),

  // Remote control eye: while the shell toolbar shows it, the in-app eye and banner step aside, and
  // banner dismissals are shared between the two.
  onToolbarEye: (cb) => ipcRenderer.on('remote:toolbar-eye', (_e, on) => cb(on)),
  getToolbarEye: () => ipcRenderer.invoke('remote:get-toolbar-eye'),
  remoteDismissed: (ids) => ipcRenderer.send('remote:dismissed-from-gator', ids),
  onRemoteDismissed: (cb) => ipcRenderer.on('remote:dismissed-changed', (_e, ids) => cb(ids)),
  getRemoteDismissed: () => ipcRenderer.invoke('remote:get-dismissed'),

  // Local skill install — opens a native file/folder dialog, reads contents,
  // returns them to the renderer for POSTing to /api/marketplace/install-local.
  // kind: 'zip' | 'folder'
  pickLocalSkill: (kind) => ipcRenderer.invoke('skill:pick-local', kind),

  // Demo projects — native "Save project to…" folder picker.
  pickDemoFolder: () => ipcRenderer.invoke('demo:pick-folder'),

  // Widget HUD — open a chat-generated HTML widget as an always-on-top
  // floating window that survives navigation. html is the raw HTML string.
  openWidgetHud: (html, opts) => ipcRenderer.invoke('widget:open-hud', html, opts),
  // Flip a currently-open widget HUD's screen-capture visibility live (used by
  // the "My Widgets" drawer eye toggle). excluded=true → hidden during capture.
  setWidgetCaptureExcluded: (widgetId, excluded) =>
    ipcRenderer.invoke('hud:set-capture-for-widget', widgetId, excluded),

  // -- Web pane pins --
  // Re-read a pinned page or element from its custom-app pane (Gator renderer only).
  webPinRecapture: (appId, locator, url) =>
    ipcRenderer.invoke('web-pin:recapture', appId, locator, url),
  webPinGoTo: (appId, url) => ipcRenderer.invoke('web-pin:go-to', appId, url),
  onWebPinCaptured: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('web-pin:captured', listener);
    return () => ipcRenderer.removeListener('web-pin:captured', listener);
  },
  onWebPinEvent: (callback) => {
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on('web-pin:event', listener);
    return () => ipcRenderer.removeListener('web-pin:event', listener);
  },
  // Host consent for an MCP server that must run outside the sandbox. The main
  // process fetches the preview, shows a native dialog, and signs on Allow; this
  // only asks. Resolves to { ok: true, digest } or { ok: false, cancelled/error }.
  requestHostConsent: (connectionId) => ipcRenderer.invoke('mcp-host-consent', connectionId),
});
