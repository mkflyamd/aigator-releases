// macOS full screen hides the traffic lights. Pages that reserve room for them
// read body.mac-fullscreen, so the shell sets it from the window's state.

function setMacFullscreenClass(webContents, fullscreen) {
  if (!webContents || webContents.isDestroyed()) return;
  webContents
    .executeJavaScript('document.body.classList.toggle("mac-fullscreen", ' + !!fullscreen + ');')
    .catch(() => {});
}

// A reloaded page has lost the class, so it is set again on every load.
function bindMacFullscreen(win, webContents) {
  win.on('enter-full-screen', () => setMacFullscreenClass(webContents, true));
  win.on('leave-full-screen', () => setMacFullscreenClass(webContents, false));
  webContents.on('did-finish-load', () => setMacFullscreenClass(webContents, win.isFullScreen()));
}

module.exports = { setMacFullscreenClass, bindMacFullscreen };
