const { app, Menu, MenuItem, BrowserWindow } = require('electron');

// Per-OS menu. macOS requires a proper application menu for standard shortcuts
// (Cmd+C/V/Q, Hide). Windows/Linux keep it minimal.
// IMPORTANT: built-in roles (role:'reload', role:'copy', etc.) target the
// BrowserWindow's OWN webContents, not our WebContentsView children. So we use
// custom menu items with explicit click handlers that target the focused view.
//
// Returns { menu, backItem, forwardItem } so main.js can update enabled state
// dynamically via MenuItem.enabled without rebuilding the whole menu.
module.exports = function buildMenu(isMac, getActiveExternalView, reloadGator, openAbout) {
  function getFocusedContents() {
    const win = BrowserWindow.getFocusedWindow();
    if (!win) return null;
    if (win.webContents.isDevToolsFocused()) return win.webContents;
    // Find the focused child view — children[0] is always Gator, not the
    // Teams/Slack/Outlook view the user is actually looking at.
    const children = win.contentView.children;
    for (const child of children) {
      if (child.webContents && !child.webContents.isDestroyed() && child.webContents.isFocused()) {
        return child.webContents;
      }
    }
    // Fallback: if no child is focused, use the active external view
    if (getActiveExternalView) {
      const v = getActiveExternalView();
      if (v && v.webContents && !v.webContents.isDestroyed()) return v.webContents;
    }
    return children.length > 0 ? children[0].webContents : win.webContents;
  }

  function reloadFocusedContents(hard) {
    const contents = getFocusedContents();
    if (!contents) return;
    if (reloadGator && reloadGator(contents, hard)) return;
    if (hard) contents.reloadIgnoringCache();
    else contents.reload();
  }

  function getNavContents() {
    if (!getActiveExternalView) return null;
    const v = getActiveExternalView();
    return v && !v.webContents.isDestroyed() ? v.webContents : null;
  }

  // Build Back/Forward as standalone MenuItems so we can mutate .enabled live.
  const backItem = new MenuItem({
    label: '← Back',
    accelerator: 'Alt+Left',
    enabled: false,
    click: () => {
      const c = getNavContents();
      if (c && c.navigationHistory.canGoBack()) c.navigationHistory.goBack();
    },
  });
  const forwardItem = new MenuItem({
    label: 'Forward →',
    accelerator: 'Alt+Right',
    enabled: false,
    click: () => {
      const c = getNavContents();
      if (c && c.navigationHistory.canGoForward()) c.navigationHistory.goForward();
    },
  });

  // The About item opens the app's own About dialog in every OS. On macOS the
  // standard role is replaced with a custom item so it reaches the same dialog.
  const aboutItem = { label: 'About AI Gator', click: () => openAbout && openAbout() };

  const template = [
    ...(isMac
      ? [
          {
            label: app.name,
            submenu: [
              aboutItem,
              { type: 'separator' },
              { role: 'hide' },
              { role: 'hideOthers' },
              { role: 'unhide' },
              { type: 'separator' },
              { role: 'quit' },
            ],
          },
        ]
      : []),
    { label: 'File', submenu: [isMac ? { role: 'close' } : { role: 'quit' }] },
    {
      label: 'Edit',
      submenu: [
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut' },
        { role: 'copy' },
        { role: 'paste' },
        ...(isMac ? [{ role: 'selectAll' }] : [{ role: 'delete' }, { role: 'selectAll' }]),
      ],
    },
    // Navigate menu — Back/Forward for native panes (OneDrive, OneNote, etc.)
    // that navigate in-pane (M15 sameHostPopupPattern). Items are disabled when
    // no navigation history exists; main.js polls canGoBack/canGoForward and
    // updates .enabled directly on the MenuItem objects (no menu rebuild needed).
    {
      label: 'Navigate',
      submenu: [backItem, forwardItem],
    },
    {
      label: 'View',
      submenu: [
        {
          label: 'Reload',
          accelerator: 'CmdOrCtrl+R',
          click: () => reloadFocusedContents(false),
        },
        {
          label: 'Hard Reload',
          accelerator: 'CmdOrCtrl+Shift+R',
          click: () => reloadFocusedContents(true),
        },
        { type: 'separator' },
        {
          label: 'Toggle DevTools',
          accelerator: 'CmdOrCtrl+Shift+I',
          click: () => {
            const c = getFocusedContents();
            if (c) c.toggleDevTools();
          },
        },
        { type: 'separator' },
        { role: 'togglefullscreen' },
      ],
    },
    {
      label: 'Window',
      submenu: [
        { role: 'minimize' },
        ...(isMac
          ? [{ role: 'zoom' }, { type: 'separator' }, { role: 'front' }]
          : [{ role: 'close' }]),
      ],
    },
    { label: 'Help', submenu: [aboutItem] },
  ];

  const menu = Menu.buildFromTemplate(template);
  return { menu, backItem, forwardItem };
};
