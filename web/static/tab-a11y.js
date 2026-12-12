// Tab semantics shared by the terminal tab strips: roles, selection state,
// panel relationships and keyboard handling (WAI-ARIA tabs, manual activation).
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.GatorTabs = api;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  function tabsOf(tab) {
    const list = tab.parentElement;
    return list ? Array.from(list.querySelectorAll('[role="tab"]')) : [tab];
  }

  function markSelected(tab, selected) {
    tab.setAttribute('aria-selected', selected ? 'true' : 'false');
    tab.setAttribute('tabindex', selected ? '0' : '-1');
  }

  // Gives `tab` its tab role and ties it to `panel`.
  function decorate(tab, panel, { id, selected }) {
    tab.id = 'gtp-tab-' + id;
    tab.setAttribute('role', 'tab');
    markSelected(tab, selected);
    if (panel) {
      panel.id = 'gtp-panel-' + id;
      panel.setAttribute('role', 'tabpanel');
      panel.setAttribute('aria-labelledby', tab.id);
      tab.setAttribute('aria-controls', panel.id);
    }
  }

  // Re-syncs aria-selected and the roving tabindex across a strip.
  function syncSelection(tabs, isSelected) {
    tabs.forEach((tab) => markSelected(tab, isSelected(tab)));
  }

  // Arrow keys, Home and End move focus; Enter and Space activate the focused tab.
  // Keys pressed on a control inside the tab (restart, close) are left alone.
  function onKeydown(e, tab, activate) {
    if (e.target !== tab) return;
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
      e.preventDefault();
      activate();
      return;
    }
    const tabs = tabsOf(tab);
    const at = tabs.indexOf(tab);
    let next = -1;
    if (e.key === 'ArrowRight') next = (at + 1) % tabs.length;
    else if (e.key === 'ArrowLeft') next = (at - 1 + tabs.length) % tabs.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabs.length - 1;
    if (next < 0) return;
    e.preventDefault();
    tabs.forEach((t, i) => t.setAttribute('tabindex', i === next ? '0' : '-1'));
    tabs[next].focus();
  }

  return { decorate, syncSelection, onKeydown };
});
