/* Link clicks in Gator's terminals. xterm's default opens a blank window and then navigates it,
   which the desktop shell blocks, so the address goes to window.open directly. */
window.gatorTermLinkHandler = {
  activate(_event, uri) {
    if (!/^https?:\/\//i.test(uri)) return;
    // A terminal link's visible text can differ from where it goes, so show the address first.
    if (window.confirm('Open this link in your browser?\n\n' + uri)) {
      window.open(uri, '_blank', 'noopener');
    }
  },
};
