// macOS full screen hides the traffic lights. Pages that reserve room for them
// read body.mac-fullscreen, so the shell sets it from the window's state.

function setMacFullscreenClass(webContents, fullscreen) {
  if (!webContents || webContents.isDestroyed()) return;
  webContents
    .executeJavaScript('document.body.classList.toggle("mac-fullscreen", ' + !!fullscreen + ');')
    .catch(() => {});
}

// A closed window leaves its child view alive, so a late load can arrive without it.
function syncMacFullscreen(win, webContents) {
  if (!win || win.isDestroyed()) return;
  setMacFullscreenClass(webContents, win.isFullScreen());
}

// A reloaded page has lost the class, so it is set again on every load.
function bindMacFullscreen(win, webContents) {
  win.on('enter-full-screen', () => setMacFullscreenClass(webContents, true));
  win.on('leave-full-screen', () => setMacFullscreenClass(webContents, false));
  webContents.on('did-finish-load', () => syncMacFullscreen(win, webContents));
}

// A popup's shell toolbar keeps its own `fullscreen` class, sent over IPC.
function bindMacToolbarFullscreen(win, webContents) {
  const send = (fullscreen) => {
    if (!webContents.isDestroyed()) webContents.send('shell:fullscreen', fullscreen);
  };
  win.on('enter-full-screen', () => send(true));
  win.on('leave-full-screen', () => send(false));
  webContents.on('did-finish-load', () => {
    if (!win.isDestroyed()) send(win.isFullScreen());
  });
}

module.exports = {
  setMacFullscreenClass,
  syncMacFullscreen,
  bindMacFullscreen,
  bindMacToolbarFullscreen,
};
