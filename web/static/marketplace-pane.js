// web/static/marketplace-pane.js
// Marketplace plane — browse catalog, manage installed, create user skills.
// Security: all catalog data is stored in data-* attributes and read with dataset,
// never interpolated into onclick handlers or innerHTML without escaping.

(function () {
  'use strict';

  let _catalog = [];
  let _installed = [];
  let _activeTab = 'browse';
  let _searchQuery = '';
  let _filterTier = 'all';
  const _updateStatus = {}; // skill id -> answer of /api/skills/share/update-check
  // Skills whose Check for update / Update click is still running. _render() rebuilds
  // every row, so the busy look lives here rather than on the button element.
  const _updateBusy = new Set();
  // Row button that should get keyboard focus back once a re-render has rebuilt it.
  let _pendingFocusKey = null;
  let _loaded = false; // the first marketplace fetch finished
  // The Add tab is a picker plus one step per door. `door` is null on the
  // picker, or 'github' | 'shared' | 'file' | 'write'. `status` is
  // '' | 'checking' | 'ready' | 'installing' | 'failed' | 'done'.
  let _addFlow = null;
  // A skill installed through the Add tab that the Installed list should
  // highlight the next time it is drawn (the "View in Installed" button).
  let _pendingHighlight = null;
  // The picker hides File or folder in the browser, where the native file
  // dialog (window.gatorShell.pickLocalSkill) does not exist.
  function _desktopPickers() {
    return !!(window.gatorShell && typeof window.gatorShell.pickLocalSkill === 'function');
  }

  // Skills currently mid-flow through the verified-plugin consent install
  // path (preview fetch → optional modal → consent-install fetch). Guards
  // against a double-click (or just a slow preview fetch) firing a second
  // concurrent flow for the same skill — see _tryAcquireInstallLock and
  // _installVerifiedPlugin (FIX 1, 2026-08-07 milestone, Increment 4b).
  const _pendingVerifiedInstalls = new Set();

  const TIER_BADGE = {
    Native: { label: 'Native', cls: 'tier-native' },
    Verified: { label: '\u2713 Verified', cls: 'tier-verified' },
    Community: { label: 'Community', cls: 'tier-community' },
    Mine: { label: 'Mine', cls: 'tier-mine' },
  };

  function _searchFor(term) {
    _activeTab = 'browse';
    _searchQuery = term.toLowerCase();
    _filterTier = 'all';
    document.querySelectorAll('.mp-tab').forEach((b) => {
      b.classList.toggle('mp-tab-active', b.dataset.tab === 'browse');
    });
    const input = document.getElementById('mp-search');
    if (input) input.value = term;
    const filter = document.getElementById('mp-tier-filter');
    if (filter) filter.value = 'all';
    _render(true);
  }

  // ── Public API ─────────────────────────────────────────────────────────────
  window.MarketplacePane = { mount, refresh };

  // ── Build content surfaces into any host element ───────────────────────────
  function _buildContent(host) {
    // Tabs first — search + tier filter are Browse-only and render under them.
    const tabs = document.createElement('div');
    tabs.className = 'marketplace-tabs';
    [
      ['browse', 'Browse'],
      ['installed', 'Installed'],
      ['add', '+ Add'],
    ].forEach(([id, label]) => {
      const btn = document.createElement('button');
      btn.className = 'mp-tab' + (id === 'browse' ? ' mp-tab-active' : '');
      btn.dataset.tab = id;
      btn.textContent = label;
      if (id === 'installed') {
        const badge = document.createElement('span');
        badge.id = 'mp-installed-count';
        badge.className = 'ap-count';
        btn.appendChild(badge);
      }
      btn.addEventListener('click', () => _switchTab(id));
      tabs.appendChild(btn);
    });

    // Search row — Browse-only. Built once and toggled on tab switch so
    // typing into the input doesn't lose focus when _render() rebuilds the
    // catalog grid on each keystroke.
    const searchRow = document.createElement('div');
    searchRow.id = 'mp-search-row';
    searchRow.className = 'marketplace-search-row';
    const searchInput = document.createElement('input');
    searchInput.id = 'mp-search';
    searchInput.type = 'text';
    searchInput.placeholder = 'Search skills…';
    searchInput.className = 'marketplace-search';
    searchInput.addEventListener('input', (e) => {
      _searchQuery = e.target.value.toLowerCase();
      _render(true);
    });
    const tierFilter = document.createElement('select');
    tierFilter.id = 'mp-tier-filter';
    tierFilter.className = 'marketplace-tier-filter';
    [
      ['all', 'All tiers'],
      ['Verified', '✓ Verified'],
      ['Community', 'Community'],
      ['Mine', 'Mine'],
    ].forEach(([val, lbl]) => {
      const opt = document.createElement('option');
      opt.value = val;
      opt.textContent = lbl;
      tierFilter.appendChild(opt);
    });
    tierFilter.addEventListener('change', (e) => {
      _filterTier = e.target.value;
      _render(true);
    });
    searchRow.appendChild(searchInput);
    searchRow.appendChild(tierFilter);

    // Content area
    const content = document.createElement('div');
    content.id = 'mp-content';
    content.className = 'marketplace-content';

    host.appendChild(tabs);
    host.appendChild(searchRow);
    host.appendChild(content);

    // Single delegated listener for install/remove buttons
    content.addEventListener('click', _handleContentClick);
    // Escape steps back to the Add picker (capture phase, so it pre-empts the
    // Settings drawer's own Escape handler while an Add step is open).
    document.addEventListener('keydown', _onAddKeydown, true);
  }

  function _onAddKeydown(e) {
    _addEscape(e);
  }

  // Mount the pane contents inside an existing host element (e.g., a drawer
  // panel). Idempotent — calling mount() twice on the same host is a no-op
  // (just refreshes data).
  function mount(host) {
    if (!host) return;
    if (host.dataset.mpMounted === '1') {
      refresh();
      return;
    }
    while (host.firstChild) host.removeChild(host.firstChild);
    _buildContent(host);
    host.dataset.mpMounted = '1';
    refresh();
  }

  // ── Tab switching ──────────────────────────────────────────────────────────
  function _switchTab(tab) {
    const changed = tab !== _activeTab;
    _activeTab = tab;
    document.querySelectorAll('.mp-tab').forEach((b) => {
      b.classList.toggle('mp-tab-active', b.dataset.tab === tab);
    });
    const searchRow = document.getElementById('mp-search-row');
    if (searchRow) searchRow.style.display = tab === 'browse' ? '' : 'none';
    _render(changed);
  }

  // ── Delegated click handler (no inline onclick) ────────────────────────────
  function _handleContentClick(e) {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    if (action === 'install') {
      const skillId = btn.dataset.skillId;
      const skill = _catalog.find((s) => s.id === skillId);
      if (skill) _install(skill, btn);
    } else if (action === 'remove') {
      _uninstall(btn.dataset.skillId);
    } else if (action === 'edit-mine') {
      _editMineSkill(btn.dataset.skillId);
    } else if (action === 'share-mine') {
      _shareMineSkill(btn.dataset.skillId);
    } else if (action === 'check-update' || action === 'apply-update') {
      _startUpdateAction(btn, action);
    } else if (action === 'disable' || action === 'enable') {
      _setSkillDisabled(btn.dataset.skillId, action === 'disable');
    }
  }

  async function _setSkillDisabled(skillId, disable) {
    const verb = disable ? 'disable' : 'enable';
    try {
      const { resp, body } = await _postJson(
        '/api/marketplace/' + verb + '/' + encodeURIComponent(skillId),
        {},
      );
      if (!resp.ok || !body || body.ok !== true) {
        _showAlert('Could not ' + verb + ': ' + _errorMessage(body), 'error');
        return;
      }
      if (typeof body.mcp_error === 'string' && body.mcp_error) {
        _showAlert(
          _mcpPartialMessage(skillId, body.mcp_error, 'enabled', body.policy_blocked === true),
          'error',
        );
      }
      await refresh();
    } catch (err) {
      _showAlert('Network error: ' + err.message, 'error');
    }
  }

  // Disabled label, dimmed row and the Disable / Enable button for one installed row.
  function _decorateInstalledRow(row, meta, actions, skill) {
    const state = _toggleState(skill);
    if (skill.disabled) {
      row.classList.add('mp-installed-disabled');
      const label = document.createElement('span');
      label.className = 'mp-installed-disabled-label';
      label.textContent = 'Disabled';
      meta.appendChild(label);
    }
    const toggleBtn = document.createElement('button');
    toggleBtn.className = 'mp-row-btn';
    toggleBtn.textContent = state.label;
    toggleBtn.dataset.action = state.action;
    toggleBtn.dataset.skillId = skill.id;
    actions.appendChild(toggleBtn);
  }

  // ── Skeleton loader ────────────────────────────────────────────────────────
  function _mkSk(...cls) {
    const d = document.createElement('div');
    d.className = cls.join(' ');
    return d;
  }
  function _renderSkeleton(content) {
    while (content.firstChild) content.removeChild(content.firstChild);
    for (let i = 0; i < 5; i++) {
      const card = _mkSk('mp-skeleton-card');
      const hdr = _mkSk('mp-sk-header');
      hdr.appendChild(_mkSk('mp-sk-line', 'mp-sk-title'));
      hdr.appendChild(_mkSk('mp-sk-line', 'mp-sk-badge'));
      card.appendChild(hdr);
      card.appendChild(_mkSk('mp-sk-line', 'mp-sk-desc'));
      card.appendChild(_mkSk('mp-sk-line', 'mp-sk-desc', 'mp-sk-short'));
      const ftr = _mkSk('mp-sk-footer');
      ftr.appendChild(_mkSk('mp-sk-line', 'mp-sk-meta'));
      ftr.appendChild(_mkSk('mp-sk-line', 'mp-sk-btn'));
      card.appendChild(ftr);
      content.appendChild(card);
    }
  }

  // ── Fetch data ─────────────────────────────────────────────────────────────
  async function refresh() {
    const content = document.getElementById('mp-content');
    // Skeleton only before the first load: swapping a long list for five skeleton
    // cards collapses the scroller, and the browser clamps scrollTop to the top.
    if (content && !_loaded) _renderSkeleton(content);
    try {
      const [catResp, instResp] = await Promise.all([
        fetch('/api/marketplace/catalog'),
        fetch('/api/marketplace/installed'),
      ]);
      _catalog = (await catResp.json()).skills || [];
      _installed = (await instResp.json()).skills || [];
      _loaded = true;
      const badge = document.getElementById('mp-installed-count');
      if (badge) {
        badge.textContent = _installed.length ? String(_installed.length) : '';
        badge.style.display = _installed.length ? '' : 'none';
      }
      _render();
    } catch (err) {
      console.error('Marketplace refresh failed:', err);
    }
  }

  // ── Render ─────────────────────────────────────────────────────────────────
  // Rebuilds #mp-content. Unless resetScroll is set (tab switch, new search), the
  // scroll position and the focused row button survive the rebuild.
  function _render(resetScroll) {
    const content = document.getElementById('mp-content');
    if (!content) return;
    const scrollTop = content.scrollTop;
    const active = document.activeElement;
    const nowhere = !active || active === document.body;
    let focusKey = null;
    if (!resetScroll) {
      if (!nowhere && content.contains(active) && active.dataset && active.dataset.action) {
        focusKey = _rowButtonKey(active.dataset.skillId, active.dataset.action);
      } else if (nowhere) {
        focusKey = _pendingFocusKey;
      }
    }
    // Clear safely
    while (content.firstChild) content.removeChild(content.firstChild);
    if (_activeTab === 'browse') _renderBrowse(content);
    else if (_activeTab === 'installed') {
      _renderInstalled(content);
      _applyPendingHighlight(content);
    } else if (_activeTab === 'add') _renderAdd(content);
    if (resetScroll) return;
    content.scrollTop = scrollTop;
    const target = focusKey ? _findRowButton(content, focusKey) : null;
    if (target && !target.disabled) target.focus({ preventScroll: true });
    // A button that is still disabled keeps its pending focus for the next render.
    if (focusKey && focusKey === _pendingFocusKey && !(target && target.disabled)) {
      _pendingFocusKey = null;
    }
  }

  // Check for update and Update are one button in two states, so they share a key.
  function _rowButtonKey(skillId, action) {
    const group = action === 'check-update' || action === 'apply-update' ? 'update' : action;
    return skillId + '|' + group;
  }

  function _findRowButton(content, key) {
    const buttons = content.querySelectorAll('button[data-action]');
    for (let i = 0; i < buttons.length; i++) {
      const b = buttons[i];
      if (_rowButtonKey(b.dataset.skillId, b.dataset.action) === key) return b;
    }
    return null;
  }

  const _TIER_TOOLTIPS = {
    Native: 'Built into AI Gator. Runs with the same access as the app.',
    // Decision #2 (2026-08-07 milestone): "Verified" = listed in a curated
    // marketplace (e.g. Anthropic's claude-plugins-official), NOT reviewed
    // by AI Gator/your admin — hence the consent gate before install.
    Verified:
      'Listed in a curated marketplace. Not reviewed by AI Gator — you’ll confirm what it does before it installs. Runs in a sandbox: reads only folders you approve, writes only to its own output folder, uses the network only if you approved it.',
    Community:
      'Unreviewed. Runs in a sandbox: reads only folders you approve, writes only to its own output folder, uses the network only if you approved it. Shorter time limit.',
    Mine: 'Created by you. Runs in the same sandbox as other installed skills: reads only folders you approve, writes only to its own output folder, uses the network only if you approved it.',
  };

  // Decision #8 (2026-08-07 milestone) coding-class helpers — pure so they're
  // unit-testable without a DOM. coding_hard (LSP) blocks the card's Install
  // button entirely (see _cardActionState); coding_soft only adds an
  // advisory and stays fully installable.
  function _isCodingSoft(skill) {
    return skill.source === 'claude-plugins-official' && skill.coding_class === 'coding_soft';
  }

  // Single source of truth for what a catalog card's action button shows —
  // 'builtin' | 'coding_redirect' | 'installed' | 'installable'. Order
  // matters: Native and coding_hard both take priority over "installed"
  // (though in practice a coding_hard entry is never installed).
  function _cardActionState(skill, isInstalled) {
    if (skill.tier === 'Native') return 'builtin';
    if (skill.source === 'claude-plugins-official' && skill.coding_class === 'coding_hard')
      return 'coding_redirect';
    if (isInstalled) return 'installed';
    return 'installable';
  }

  // Extract a human-readable message from a fetch response body, handling
  // the object-shaped `detail` the 403 coding_hard response and the 400
  // orphan_resolution_required response both use (fix for the
  // '[object Object]' bug — 2026-08-07 milestone, Increment 4).
  //
  // Always returns a string. If a future nested error shape puts a
  // non-string value on d.message/d.error, stringify it rather than
  // returning it raw — otherwise the caller's string concatenation
  // ('Install failed: ' + _errorMessage(data)) would coerce it via
  // toString() and reproduce the exact "[object Object]" bug this function
  // exists to fix, just one level deeper (FIX 3, Increment 4b — defensive,
  // no live backend response triggers this today).
  function _errorMessage(data) {
    const d = data && data.detail;
    if (d && typeof d === 'object') {
      const msg = d.message || d.error;
      if (msg !== undefined) return typeof msg === 'string' ? msg : JSON.stringify(msg);
      return JSON.stringify(d);
    }
    return d || (data && data.error) || 'Unknown error';
  }

  // ── Install approval (permission card) and CSRF ───────────────────────────
  // Every install POST carries the CSRF header; on a 403 the token is fetched
  // again and the call is retried once, but only when the token actually
  // changed (a 403 for another reason, e.g. not_installable, is not retried).
  async function _postJson(url, payload) {
    const sent = window.__CSRF_TOKEN__ || '';
    const send = () =>
      fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': window.__CSRF_TOKEN__ || '',
        },
        body: JSON.stringify(payload || {}),
      });
    let resp = await send();
    if (resp.status === 403) {
      const fresh = await fetch('/api/csrf');
      if (fresh.ok) {
        const token = (await fresh.json()).csrf_token || '';
        if (token && token !== sent) {
          window.__CSRF_TOKEN__ = token;
          resp = await send();
        }
      }
    }
    let body = null;
    try {
      body = await resp.json();
    } catch (e) {
      body = null;
    }
    return { resp, body };
  }

  function _permissionLines(summary) {
    const lines = summary && Array.isArray(summary.lines) ? summary.lines : [];
    return lines.filter((l) => typeof l === 'string' && l.trim() !== '');
  }

  // The second install call: the same payload plus the approval and the digest
  // the card showed. pinned_ref is sent only when the server returned one.
  function _consentPayload(payload, firstBody) {
    const out = Object.assign({}, payload, {
      consent: true,
      digest: (firstBody && firstBody.summary && firstBody.summary.digest) || '',
    });
    if (firstBody && firstBody.resolved_ref) out.pinned_ref = firstBody.resolved_ref;
    return out;
  }

  function _toggleState(skill) {
    return skill && skill.disabled
      ? { action: 'enable', label: 'Enable' }
      : { action: 'disable', label: 'Disable' };
  }

  function _appendPermissionList(container, summary) {
    const lines = _permissionLines(summary);
    if (!lines.length) return;
    const intro = document.createElement('p');
    intro.textContent = 'This package asks for the access below:';
    container.appendChild(intro);
    const ul = document.createElement('ul');
    ul.className = 'mp-permission-list';
    lines.forEach((line) => {
      const li = document.createElement('li');
      li.textContent = line;
      ul.appendChild(li);
    });
    container.appendChild(ul);
  }

  // Standalone permission card. Resolves true on approval, false on cancel or Escape.
  function _confirmPermissions(title, summary, confirmLabel) {
    return new Promise((resolve) => {
      const prevFocus = document.activeElement;
      const titleId = 'mp-perm-title-' + Date.now();
      const overlay = document.createElement('div');
      overlay.className = 'mp-modal-overlay';
      const modal = document.createElement('div');
      modal.className = 'mp-modal';
      modal.setAttribute('role', 'dialog');
      modal.setAttribute('aria-modal', 'true');
      modal.setAttribute('aria-labelledby', titleId);

      const heading = document.createElement('div');
      heading.className = 'mp-modal-title';
      heading.id = titleId;
      heading.textContent = title;

      const body = document.createElement('div');
      body.className = 'mp-modal-body';
      _appendPermissionList(body, summary);
      const note = document.createElement('p');
      note.textContent = 'Nothing is installed until you approve.';
      body.appendChild(note);

      const actions = document.createElement('div');
      actions.className = 'mp-modal-actions';
      const cancelBtn = document.createElement('button');
      cancelBtn.className = 'btn-secondary';
      cancelBtn.textContent = 'Cancel';
      const approveBtn = document.createElement('button');
      approveBtn.className = 'btn-primary';
      approveBtn.textContent = confirmLabel || 'Install';

      const finish = (approved) => {
        overlay.remove();
        document.removeEventListener('keydown', onKey, true);
        if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
        resolve(approved);
      };
      const onKey = (e) => {
        if (e.key === 'Escape') {
          e.stopPropagation();
          e.preventDefault();
          finish(false);
          return;
        }
        if (e.key === 'Tab') {
          if (e.shiftKey && document.activeElement === cancelBtn) {
            e.preventDefault();
            approveBtn.focus();
          } else if (!e.shiftKey && document.activeElement === approveBtn) {
            e.preventDefault();
            cancelBtn.focus();
          }
        }
      };
      cancelBtn.addEventListener('click', () => finish(false));
      approveBtn.addEventListener('click', () => finish(true));

      actions.appendChild(cancelBtn);
      actions.appendChild(approveBtn);
      modal.appendChild(heading);
      modal.appendChild(body);
      modal.appendChild(actions);
      overlay.appendChild(modal);
      document.body.appendChild(overlay);
      document.addEventListener('keydown', onKey, true);
      cancelBtn.focus();
    });
  }

  // First call without consent, card, second call with consent and the digest.
  // Anything that is not a consent answer (an error, an unexpected success) is
  // returned untouched for the caller to handle.
  async function _postWithApproval(url, payload, title, confirmLabel, onApproved) {
    const first = await _postJson(url, payload);
    if (!first.resp.ok || !first.body || !first.body.consent_required) return first;
    const approved = await _confirmPermissions(title, first.body.summary, confirmLabel);
    if (!approved) return { cancelled: true };
    if (onApproved) onApproved();
    return _postJson(url, _consentPayload(payload, first.body));
  }

  // Collision-detection predicate for decision #10 ("show both... on a
  // runtime skill-id clash, prompt 'replace?'") — pulled out as a pure
  // function, same reasoning as _cardActionState/_isCodingSoft above, so
  // it's unit-testable without a DOM (FIX 4, Increment 4b). Native is
  // excluded because Native skills share bare ids with catalog entries
  // (e.g. "github", "slack") without being a real install a user could
  // "replace" — see _installVerifiedPlugin's call site for the full
  // rationale. claude-plugins-official is excluded so re-checking an
  // already-installed Verified plugin against itself isn't flagged as a
  // "different source" collision.
  function _findCollisionEntry(skill, installedList) {
    return installedList.find(
      (e) => e.tier !== 'Native' && e.id === skill.id && e.source !== 'claude-plugins-official',
    );
  }

  // Pure guard-check for the pending-install Set — takes the Set explicitly
  // (rather than closing over module state) so it's unit-testable via the
  // same DOM-free extractFn pattern as the helpers above (FIX 1, Increment
  // 4b). Returns true (lock acquired) on first call for a given id, false
  // (already in flight — caller should no-op) on any call while that id is
  // still pending.
  function _tryAcquireInstallLock(pendingSet, skillId) {
    if (pendingSet.has(skillId)) return false;
    pendingSet.add(skillId);
    return true;
  }

  // Pure function: derive the MCP state label for an installed plugin bundle
  // from its `mcp_status` object (populated server-side by _enrich_plugin_
  // bundle_mcp_state in routes/marketplace.py). Returns one of:
  //   'none'        — no MCP connections registered
  //   'healthy'     — all connections enabled, none pending/failed/disabled/missing
  //   'setup'       — ALL connections need secrets (none enabled/failed/disabled/missing)
  //   'failed'      — ALL connections failed to connect (none enabled/pending/disabled)
  //   'disabled'    — ALL connections explicitly disabled (enabled=false, no error/secrets)
  //   'missing'     — ALL connection ids are absent from the live connections list
  //   'quarantined' — all enabled but some tools quarantined
  //   'mixed'       — any combination across states
  //
  // Pure so it is unit-testable without a DOM (same pattern as
  // _cardActionState/_isCodingSoft/_findCollisionEntry). Takes the
  // `mcp_status` sub-object directly, not the whole skill record.
  function _pluginMcpState(mcpStatus) {
    if (!mcpStatus || mcpStatus.total === 0) return 'none';
    const { total, enabled, pending, failed, disabled = 0, missing = 0, quarantined } = mcpStatus;
    // All-one-state fast paths — only report a pure state when every connection
    // is in that same state (avoids hiding a mixed problem behind a clean label).
    if (missing === total) return 'missing';
    if (pending === total) return 'setup';
    if (failed === total) return 'failed';
    if (disabled === total) return 'disabled';
    // Any "bad" state mixed in with others → mixed
    if (missing > 0 || pending > 0 || failed > 0 || disabled > 0) return 'mixed';
    // All-enabled: quarantined tools are a separate concern (the connections
    // are working but some tools were rejected by the provider compat layer).
    if (quarantined > 0) return 'quarantined';
    if (enabled === total) return 'healthy';
    return 'mixed';
  }

  // A persisted skill_ids list is the bundle invariant used by uninstall too.
  // Source is not reliable here: URL-imported plugin bundles use source="url".
  function _isInstalledPluginBundle(skill) {
    return Array.isArray(skill && skill.skill_ids);
  }

  function _makeBadge(tier) {
    const cfg = TIER_BADGE[tier] || TIER_BADGE.Community;
    const span = document.createElement('span');
    span.className = 'mp-tier-badge ' + cfg.cls;
    span.textContent = cfg.label;
    span.title = _TIER_TOOLTIPS[tier] || tier;
    return span;
  }

  // Capability vocabulary — used by the legend strip and per-card badges.
  // Keep in sync with the spec's "Capability badges" section.
  // Build the MCP capability icon — matches the MCP tab icon in the drawer
  // rail so the two surfaces share a visual. Constructed via DOM APIs (not
  // innerHTML) to avoid XSS warnings even though the markup is static.
  function _buildMcpSvg() {
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('width', '13');
    svg.setAttribute('height', '13');
    svg.setAttribute('viewBox', '0 0 180 180');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '14');
    svg.setAttribute('stroke-linecap', 'round');
    const paths = [
      'M18 84.8528L85.8822 16.9706C95.2548 7.59798 110.451 7.59798 119.823 16.9706C129.196 26.3431 129.196 41.5391 119.823 50.9117L68.5581 102.177',
      'M69.2652 101.47L119.823 50.9117C129.196 41.5391 144.392 41.5391 153.765 50.9117L154.118 51.2652C163.491 60.6378 163.491 75.8338 154.118 85.2063L92.7248 146.6C89.6006 149.724 89.6006 154.789 92.7248 157.913L105.331 170.52',
      'M102.853 33.9411L52.6482 84.1457C43.2756 93.5183 43.2756 108.714 52.6482 118.087C62.0208 127.459 77.2167 127.459 86.5893 118.087L136.794 67.8822',
    ];
    paths.forEach((d) => {
      const p = document.createElementNS(NS, 'path');
      p.setAttribute('d', d);
      svg.appendChild(p);
    });
    return svg;
  }

  // Render the per-card capability badge row. Only renders badges for
  // capabilities the skill actually has — no dimmed placeholders. Today
  // that's 'instructions' (every skill has SKILL.md) and 'tools' (driven
  // by skill.has_tools). The plugin loader branch will start populating
  // has_agents/has_hooks/has_mcp on the skill record.
  function _buildCapBadges(skill) {
    const row = document.createElement('div');
    row.className = 'skill-cap-row';
    const caps = [
      { emoji: '📝', tip: 'Markdown instructions Gator follows for this skill.', active: true },
      {
        emoji: '🔧',
        tip: 'Python functions Gator can call (tools.py).',
        active: !!skill.has_tools,
      },
      {
        emoji: '🤖',
        tip: 'Specialist sub-agents declared by the skill.',
        active: !!skill.has_agents,
      },
      {
        emoji: '🪝',
        tip: 'Event triggers fired by Gator at lifecycle points.',
        active: !!skill.has_hooks,
      },
      {
        svg: true,
        tip: 'Model Context Protocol servers bundled with the skill.',
        active: !!skill.has_mcp,
      },
    ];
    caps.forEach((cap) => {
      if (!cap.active) return;
      const b = document.createElement('span');
      b.className = 'skill-cap-badge';
      b.title = cap.tip;
      b.dataset.active = '1';
      if (cap.svg) b.appendChild(_buildMcpSvg());
      else b.textContent = cap.emoji;
      row.appendChild(b);
    });
    return row;
  }

  function _renderMcpCta(content) {
    const card = document.createElement('div');
    card.className = 'ap-card mp-mcp-cta';

    const top = document.createElement('div');
    top.className = 'mp-card-top';

    const plug = document.createElement('span');
    plug.className = 'mp-mcp-cta-icon';
    plug.textContent = '🔌';
    top.appendChild(plug);

    const name = document.createElement('span');
    name.className = 'mp-skill-name';
    name.textContent = 'Connect an MCP Server';
    top.appendChild(name);

    const desc = document.createElement('div');
    desc.className = 'mp-skill-desc';
    desc.textContent =
      'Any MCP-compatible tool becomes a /skill — paste a URL and AI Gator discovers the rest.';

    const actions = document.createElement('div');
    actions.className = 'ap-card-actions';
    actions.style.justifyContent = 'flex-end';

    const btn = document.createElement('button');
    btn.className = 'ap-card-btn primary';
    btn.textContent = '+ Connect';
    btn.addEventListener('click', () => {
      if (typeof window.openSettingsPanel === 'function') {
        window.openSettingsPanel('mcp');
        // Give drawer time to open, then scroll MCP into view
        setTimeout(() => {
          const mcpList = document.getElementById('mcp-connections-list');
          if (mcpList) mcpList.scrollIntoView({ behavior: 'smooth', block: 'start' });
          document.getElementById('mcp-add-btn')?.click();
        }, 320);
      }
    });
    actions.appendChild(btn);

    card.appendChild(top);
    card.appendChild(desc);
    card.appendChild(actions);
    content.appendChild(card);
  }

  function _renderBrowse(content) {
    // Only show MCP CTA when not actively searching/filtering
    if (!_searchQuery && _filterTier === 'all') _renderMcpCta(content);

    // Only user-installed skills count as "installed" for the catalog badge —
    // Native skills share IDs with marketplace entries (docx, excel, ppt, …),
    // so including them here would falsely mark those catalog entries as installed.
    const installedIds = new Set(_installed.filter((s) => s.tier !== 'Native').map((s) => s.id));
    // Decision #10 ("show both... on a runtime skill-id clash, prompt
    // 'replace?'"): a claude-plugins-official entry must show its OWN
    // install state, not "Installed" just because some other source
    // happens to share the same bare id (e.g. "skill-creator" exists as
    // both a Community import and a claude-plugins-official plugin —
    // confirmed against the live catalog while verifying this increment).
    // Using the generic installedIds set for Verified cards would disable
    // the Install button before the user could ever reach the
    // consent/collision-prompt flow (_installVerifiedPlugin). Same-source
    // installed state is what actually reflects "this exact catalog entry
    // is installed".
    const verifiedInstalledIds = new Set(
      _installed.filter((s) => s.source === 'claude-plugins-official').map((s) => s.id),
    );
    const filtered = _catalog.filter((s) => {
      if (_filterTier !== 'all' && s.tier !== _filterTier) return false;
      if (_searchQuery) {
        const hay = (s.name + ' ' + s.description + ' ' + s.category).toLowerCase();
        if (!hay.includes(_searchQuery)) return false;
      }
      return true;
    });

    if (!filtered.length) {
      const empty = document.createElement('div');
      empty.className = 'ap-empty-state';
      const icon = document.createElement('div');
      icon.className = 'ap-empty-icon';
      icon.textContent = '🔍';
      const title = document.createElement('div');
      title.className = 'ap-empty-title';
      title.textContent = 'No skills found';
      const sub = document.createElement('div');
      sub.className = 'ap-empty-sub';
      sub.textContent = 'Try a different search or filter.';
      empty.appendChild(icon);
      empty.appendChild(title);
      empty.appendChild(sub);
      content.appendChild(empty);
      return;
    }

    // Group by tier in display order
    const TIER_ORDER = ['Native', 'Verified', 'Community', 'Mine'];
    const grouped = {};
    TIER_ORDER.forEach((t) => {
      grouped[t] = [];
    });
    filtered.forEach((skill) => {
      const t = skill.tier || 'Community';
      if (!grouped[t]) grouped[t] = [];
      grouped[t].push(skill);
    });

    TIER_ORDER.forEach((tier) => {
      const skills = grouped[tier];
      if (!skills || !skills.length) return;

      // For the Verified tier, split Plugin Bundles (claude-plugins-official)
      // from standalone Verified skills so users can see them distinctly.
      if (tier === 'Verified') {
        const bundles = skills.filter((s) => s.source === 'claude-plugins-official');
        const standalone = skills.filter((s) => s.source !== 'claude-plugins-official');
        if (bundles.length) {
          const hdr = document.createElement('div');
          hdr.className = 'ap-section-header';
          hdr.appendChild(document.createTextNode('PLUGIN BUNDLES\u00A0'));
          const badge = document.createElement('span');
          badge.className = 'ap-count';
          badge.textContent = String(bundles.length);
          hdr.appendChild(badge);
          content.appendChild(hdr);
          bundles.forEach((skill) =>
            _renderCatalogCard(skill, verifiedInstalledIds, installedIds, content),
          );
        }
        if (standalone.length) {
          const hdr = document.createElement('div');
          hdr.className = 'ap-section-header';
          hdr.appendChild(document.createTextNode('VERIFIED\u00A0'));
          const badge = document.createElement('span');
          badge.className = 'ap-count';
          badge.textContent = String(standalone.length);
          hdr.appendChild(badge);
          content.appendChild(hdr);
          standalone.forEach((skill) =>
            _renderCatalogCard(skill, verifiedInstalledIds, installedIds, content),
          );
        }
        return;
      }

      // Section header for all other tiers
      const hdr = document.createElement('div');
      hdr.className = 'ap-section-header';
      hdr.appendChild(document.createTextNode(tier.toUpperCase() + '\u00A0'));
      const badge = document.createElement('span');
      badge.className = 'ap-count';
      badge.textContent = String(skills.length);
      hdr.appendChild(badge);
      content.appendChild(hdr);

      skills.forEach((skill) =>
        _renderCatalogCard(skill, verifiedInstalledIds, installedIds, content),
      );
    });
  }

  function _renderCatalogCard(skill, verifiedInstalledIds, installedIds, content) {
    const card = document.createElement('div');
    card.className = 'ap-card';

    const top = document.createElement('div');
    top.className = 'mp-card-top';
    top.appendChild(_makeBadge(skill.tier));
    if (skill.source === 'claude-plugins-official') {
      const pluginLabel = document.createElement('span');
      pluginLabel.className = 'mp-plugin-bundle-label';
      pluginLabel.textContent = 'Plugin Bundle';
      top.appendChild(pluginLabel);
    }
    const name = document.createElement('span');
    name.className = 'mp-skill-name';
    name.textContent = skill.name;
    top.appendChild(name);
    if (skill.install_count) {
      const cnt = document.createElement('span');
      cnt.className = 'mp-install-count';
      cnt.textContent = skill.install_count.toLocaleString() + ' installs';
      top.appendChild(cnt);
    }

    const desc = document.createElement('div');
    desc.className = 'mp-skill-desc';
    desc.textContent = skill.description;

    top.appendChild(_buildCapBadges(skill));

    // Coding redirect (decision #8, 2026-08-07 milestone): coding_hard
    // (LSP) plugins can't run in chat at all — no Install, no click-
    // through to the consent flow. coding_soft (repo-acting) plugins
    // stay fully installable; just show an advisory pointing at the
    // Coding Agent.
    if (_isCodingSoft(skill)) {
      const advisory = document.createElement('div');
      advisory.className = 'mp-coding-advisory';
      advisory.textContent = '⚙️ Works best in the Coding Agent';
      card.appendChild(advisory);
    }

    const footer = document.createElement('div');
    footer.className = 'mp-card-footer';
    const btn = document.createElement('button');
    const isInstalled =
      skill.source === 'claude-plugins-official'
        ? verifiedInstalledIds.has(skill.id)
        : installedIds.has(skill.id);
    const state = _cardActionState(skill, isInstalled);
    const isPluginBundle = skill.source === 'claude-plugins-official';
    if (state === 'builtin') {
      btn.className = 'ap-card-btn';
      btn.textContent = 'Built-in';
      btn.disabled = true;
    } else if (state === 'coding_redirect') {
      btn.className = 'ap-card-btn';
      btn.textContent = 'Use the Coding Agent';
      btn.disabled = true;
      btn.title =
        'This is a coding-oriented plugin and can\u2019t run in Gator chat. Use the Coding Agent instead.';
    } else if (state === 'installed') {
      btn.className = 'ap-card-btn';
      btn.textContent = isPluginBundle ? 'Plugin Installed' : 'Installed';
      btn.disabled = true;
    } else {
      btn.className = 'ap-card-btn primary';
      btn.textContent = isPluginBundle ? 'Review & Install Plugin' : 'Install';
      btn.dataset.action = 'install';
      btn.dataset.skillId = skill.id;
    }
    footer.appendChild(btn);

    card.appendChild(top);
    card.appendChild(desc);
    card.appendChild(footer);
    content.appendChild(card);
  }

  function _renderInstalled(content) {
    if (!_installed.length) {
      const empty = document.createElement('div');
      empty.className = 'ap-empty-state';

      const icon = document.createElement('div');
      icon.className = 'ap-empty-icon';
      icon.textContent = '🧩';

      const title = document.createElement('div');
      title.className = 'ap-empty-title';
      title.textContent = 'No skills installed yet';

      const sub = document.createElement('div');
      sub.className = 'ap-empty-sub';
      sub.textContent = 'Browse the catalog to add capabilities to AI Gator.';

      const examples = document.createElement('div');
      examples.className = 'ap-empty-examples';

      [
        { icon: '📄', term: 'docx', text: "Search for 'docx' to edit Word documents" },
        { icon: '📊', term: 'xlsx', text: "Search for 'xlsx' to work with spreadsheets" },
        { icon: '📑', term: 'pdf', text: "Search for 'pdf' to handle PDF files" },
      ].forEach(({ icon: chipIcon, term, text }) => {
        const chip = document.createElement('button');
        chip.className = 'ap-example-chip';
        const i = document.createElement('span');
        i.textContent = chipIcon;
        const t = document.createElement('span');
        t.textContent = text;
        chip.appendChild(i);
        chip.appendChild(t);
        chip.addEventListener('click', () => _searchFor(term));
        examples.appendChild(chip);
      });

      empty.appendChild(icon);
      empty.appendChild(title);
      empty.appendChild(sub);
      empty.appendChild(examples);
      content.appendChild(empty);
      return;
    }
    const nativeSkills = _installed.filter((s) => s.tier === 'Native');
    const pluginBundles = _installed.filter(
      (s) => s.tier !== 'Native' && _isInstalledPluginBundle(s),
    );
    const standaloneSkills = _installed.filter(
      (s) => s.tier !== 'Native' && !_isInstalledPluginBundle(s),
    );

    // Plugin bundles — shown first with their own section header and richer detail
    if (pluginBundles.length) {
      const hdr = document.createElement('div');
      hdr.className = 'ap-section-header';
      hdr.appendChild(document.createTextNode('INSTALLED PLUGIN BUNDLES\u00A0'));
      const badge = document.createElement('span');
      badge.className = 'ap-count';
      badge.textContent = String(pluginBundles.length);
      hdr.appendChild(badge);
      content.appendChild(hdr);

      pluginBundles.forEach((skill) => {
        const row = document.createElement('div');
        row.className = 'mp-installed-row mp-installed-plugin-bundle tier-verified';

        const text = document.createElement('div');
        text.className = 'mp-installed-text';

        const meta = document.createElement('div');
        meta.className = 'mp-installed-meta';
        const tierLabel = document.createElement('span');
        tierLabel.className = 'mp-installed-tier';
        tierLabel.textContent = 'Plugin Bundle';
        meta.appendChild(tierLabel);
        meta.appendChild(_buildCapBadges(skill));
        const ver = document.createElement('span');
        ver.className = 'mp-installed-version';
        ver.textContent = 'v' + (skill.version || '?');
        meta.appendChild(ver);

        const name = document.createElement('div');
        name.className = 'mp-installed-name';
        name.textContent = skill.display_name || skill.id;

        // Show bundled skill count and live MCP connection state
        const skillCount = Array.isArray(skill.skill_ids) ? skill.skill_ids.length : 0;
        const mcpSt = skill.mcp_status || null;
        const mcpState = _pluginMcpState(mcpSt);
        const mcpTotal = mcpSt ? mcpSt.total : 0;

        const detail = document.createElement('div');
        detail.className = 'mp-installed-plugin-detail';
        const parts = [];
        if (skillCount > 0) parts.push(skillCount + ' skill' + (skillCount === 1 ? '' : 's'));
        if (mcpTotal > 0) {
          parts.push(mcpTotal + ' MCP connection' + (mcpTotal === 1 ? '' : 's'));
        }
        detail.textContent = parts.join(' \u00B7 ');

        if (mcpState === 'setup') {
          const note = document.createElement('span');
          note.className = 'mp-plugin-setup-needed';
          note.textContent = ' \u2014 Setup required (Settings \u2192 Connections)';
          detail.appendChild(note);
        } else if (mcpState === 'failed') {
          const note = document.createElement('span');
          note.className = 'mp-plugin-mcp-failed';
          note.textContent = ' \u2014 Connection failed';
          detail.appendChild(note);
        } else if (mcpState === 'disabled') {
          const note = document.createElement('span');
          note.className = 'mp-plugin-mcp-warn';
          note.textContent = ' \u2014 Disabled';
          detail.appendChild(note);
        } else if (mcpState === 'missing') {
          const note = document.createElement('span');
          note.className = 'mp-plugin-mcp-failed';
          note.textContent = ' \u2014 Connection missing (repair required)';
          detail.appendChild(note);
        } else if (mcpState === 'quarantined') {
          const note = document.createElement('span');
          note.className = 'mp-plugin-mcp-warn';
          note.textContent = ' \u2014 Tools quarantined';
          detail.appendChild(note);
        } else if (mcpState === 'mixed') {
          const note = document.createElement('span');
          note.className = 'mp-plugin-mcp-warn';
          note.textContent = ' \u2014 Partial setup';
          detail.appendChild(note);
        }

        text.appendChild(meta);
        text.appendChild(name);
        if (parts.length || mcpState !== 'none') text.appendChild(detail);

        const actions = document.createElement('div');
        actions.className = 'mp-installed-actions';
        _decorateInstalledRow(row, meta, actions, skill);
        const removeBtn = document.createElement('button');
        removeBtn.className = 'mp-row-btn mp-row-btn-danger';
        removeBtn.textContent = 'Remove';
        removeBtn.dataset.action = 'remove';
        removeBtn.dataset.skillId = skill.id;
        actions.appendChild(removeBtn);

        row.appendChild(text);
        row.appendChild(actions);
        content.appendChild(row);
      });
    }

    // Standalone user-installed skills — roomy cards: left column has meta-strip
    // (tier + caps + version) on top and skill name below; right column has Edit/Remove
    // vertically centered across both lines.
    if (standaloneSkills.length) {
      if (pluginBundles.length) {
        const hdr = document.createElement('div');
        hdr.className = 'ap-section-header';
        hdr.appendChild(document.createTextNode('INSTALLED SKILLS\u00A0'));
        const badge = document.createElement('span');
        badge.className = 'ap-count';
        badge.textContent = String(standaloneSkills.length);
        hdr.appendChild(badge);
        content.appendChild(hdr);
      }
    }

    standaloneSkills.forEach((skill) => {
      const row = document.createElement('div');
      row.className = 'mp-installed-row tier-' + (skill.tier || '').toLowerCase();
      row.dataset.skillId = skill.id;

      const text = document.createElement('div');
      text.className = 'mp-installed-text';

      const meta = document.createElement('div');
      meta.className = 'mp-installed-meta';
      const tierLabel = document.createElement('span');
      tierLabel.className = 'mp-installed-tier';
      tierLabel.textContent = skill.tier || '';
      meta.appendChild(tierLabel);
      meta.appendChild(_buildCapBadges(skill));
      const ver = document.createElement('span');
      ver.className = 'mp-installed-version';
      ver.textContent = 'v' + (skill.version || '?');
      meta.appendChild(ver);
      const sharedChip = _sharedChip(skill);
      if (sharedChip) meta.appendChild(sharedChip);
      const received =
        skill.tier === 'Community' && !!(skill.share_source && skill.share_source.folder_id);
      const updateState = received ? _updateStatus[skill.id] : null;
      const updateNote = updateState ? _updateNote(updateState) : '';
      if (updateNote) {
        const span = document.createElement('span');
        span.className = 'mp-update-note';
        span.textContent = updateNote;
        meta.appendChild(span);
      }

      const name = document.createElement('div');
      name.className = 'mp-installed-name';
      name.textContent = skill.display_name || skill.id;

      text.appendChild(meta);
      text.appendChild(name);

      const actions = document.createElement('div');
      actions.className = 'mp-installed-actions';
      _decorateInstalledRow(row, meta, actions, skill);
      if (skill.tier === 'Mine') {
        const editBtn = document.createElement('button');
        editBtn.className = 'mp-row-btn';
        editBtn.textContent = 'Edit';
        editBtn.dataset.action = 'edit-mine';
        editBtn.dataset.skillId = skill.id;
        actions.appendChild(editBtn);
        const shareBtn = document.createElement('button');
        shareBtn.className = 'mp-row-btn';
        shareBtn.textContent = 'Share';
        shareBtn.title = 'Share with colleagues through OneDrive, or download a file';
        shareBtn.dataset.action = 'share-mine';
        shareBtn.dataset.skillId = skill.id;
        actions.appendChild(shareBtn);
      }
      const updateBtn = _updateButton(received, skill, updateState);
      if (updateBtn) actions.appendChild(updateBtn);
      const removeBtn = document.createElement('button');
      removeBtn.className = 'mp-row-btn mp-row-btn-danger';
      removeBtn.textContent = 'Remove';
      removeBtn.dataset.action = 'remove';
      removeBtn.dataset.skillId = skill.id;
      actions.appendChild(removeBtn);

      row.appendChild(text);
      row.appendChild(actions);
      content.appendChild(row);
    });

    // Single grouped card for all native skills at the bottom
    if (nativeSkills.length) {
      const card = document.createElement('div');
      card.className = 'ap-card mp-native-group';

      const top = document.createElement('div');
      top.className = 'mp-card-top';
      top.appendChild(_makeBadge('Native'));
      const title = document.createElement('span');
      title.className = 'mp-skill-name';
      title.textContent = 'Built-in Skills';
      top.appendChild(title);
      const count = document.createElement('span');
      count.className = 'ap-count';
      count.textContent = String(nativeSkills.length);
      top.appendChild(count);

      const list = document.createElement('div');
      list.className = 'mp-native-list';
      const sorted = [...nativeSkills].sort((a, b) =>
        (a.display_name || a.id).localeCompare(b.display_name || b.id),
      );
      sorted.forEach((s) => {
        const item = document.createElement('span');
        item.className = 'mp-native-item';
        item.textContent = s.display_name || s.name || s.id;
        list.appendChild(item);
      });

      card.appendChild(top);
      card.appendChild(list);
      content.appendChild(card);
    }
  }

  // ── Add tab: a picker, then one step per door ─────────────────────────────
  // State lives in _addFlow; _addHost is the #mp-content element it draws into,
  // so internal transitions redraw in place instead of rebuilding the whole pane.
  let _addHost = null;

  function _emptyAddFlow(door, opts) {
    return {
      door: door || null, // null | 'github' | 'shared' | 'file' | 'write'
      status: '', // '' | 'checking' | 'ready' | 'installing' | 'failed' | 'done'
      url: '',
      preview: null,
      error: '',
      message: '',
      installError: '',
      orphan: '',
      pickedName: '',
      form: null,
      desktop: opts && opts.desktop !== undefined ? opts.desktop : _desktopPickers(),
      doneSkillId: '',
      doneName: '',
    };
  }

  function _resetAddFlow(door, opts) {
    _addFlow = _emptyAddFlow(door, opts);
    return _addFlow;
  }

  function _redrawAdd() {
    if (!_addHost) return;
    while (_addHost.firstChild) _addHost.removeChild(_addHost.firstChild);
    _renderAdd(_addHost);
  }

  function _pickDoor(door) {
    const desktop = _addFlow ? _addFlow.desktop : true;
    _resetAddFlow(door, { desktop: desktop });
    _redrawAdd();
  }

  function _renderAdd(content) {
    _addHost = content;
    if (!_addFlow) _resetAddFlow(null);
    // The flag is resolved once when the flow starts; a re-render keeps it, so
    // the desktop-only File row never flickers mid-flow.
    if (_addFlow.desktop === undefined) _addFlow.desktop = _desktopPickers();
    if (!_addFlow.door) {
      _renderPicker(content);
      return;
    }
    if (_addFlow.door === 'github' || _addFlow.door === 'shared') {
      _renderLinkStep(content);
      return;
    }
    if (_addFlow.door === 'file') {
      _renderFileStep(content);
      return;
    }
    _renderWriteStep(content);
  }

  const _ADD_ICONS = {
    link: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1"/><path d="M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1-1"/></svg>',
    folder:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
    people:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.5-3.5 3-5.5 6.5-5.5s6 2 6.5 5.5"/><path d="M16 4.7a3.5 3.5 0 0 1 0 6.6M18 14.8c2 .6 3.3 2.4 3.5 5.2"/></svg>',
    pencil:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20l1-4L17 4a2 2 0 0 1 3 3L8 19z"/></svg>',
    doc: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/></svg>',
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>',
    back: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg>',
    chev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 18l6-6-6-6"/></svg>',
  };

  function _addBusy(flow) {
    return flow.status === 'approving' || flow.status === 'installing';
  }

  function _addBack(content) {
    const back = document.createElement('button');
    back.type = 'button';
    back.className = 'mp-add-back';
    back.dataset.addAction = 'back';
    back.disabled = _addBusy(_addFlow);
    const arrow = document.createElement('span');
    arrow.className = 'mp-add-chev';
    arrow.innerHTML = _ADD_ICONS.back;
    back.appendChild(arrow);
    back.appendChild(document.createTextNode('Add a skill'));
    back.addEventListener('click', () => {
      if (_addBusy(_addFlow)) return;
      _resetAddFlow(null);
      _redrawAdd();
    });
    content.appendChild(back);
  }

  function _renderPicker(content) {
    const wrap = document.createElement('div');
    wrap.className = 'mp-add-picker';
    const title = document.createElement('div');
    title.className = 'mp-add-title';
    title.textContent = 'Add a skill';
    wrap.appendChild(title);
    const sub = document.createElement('div');
    sub.className = 'mp-add-sub';
    sub.textContent = 'Pick how you want to start';
    wrap.appendChild(sub);

    const rows = [
      ['github', 'link', 'GitHub link', 'A skill or plugin from a repo or folder on GitHub'],
      ['file', 'folder', 'File or folder', 'A .zip, .skill or folder on this computer'],
      ['shared', 'people', 'Shared with you', 'A link someone sent you'],
      ['write', 'pencil', 'Write your own', 'Describe it in plain words, no code'],
    ];
    const list = document.createElement('div');
    list.className = 'mp-add-opts';
    for (const [door, icon, label, blurb] of rows) {
      if (door === 'file' && !_addFlow.desktop) continue;
      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'mp-add-opt';
      row.dataset.addDoor = door;
      const tile = document.createElement('span');
      tile.className = 'mp-add-tile';
      tile.innerHTML = _ADD_ICONS[icon];
      const text = document.createElement('span');
      text.className = 'mp-add-opt-text';
      const b = document.createElement('b');
      b.textContent = label;
      const span = document.createElement('span');
      span.textContent = blurb;
      text.appendChild(b);
      text.appendChild(span);
      const chev = document.createElement('span');
      chev.className = 'mp-add-chev';
      chev.innerHTML = _ADD_ICONS.chev;
      row.appendChild(tile);
      row.appendChild(text);
      row.appendChild(chev);
      row.addEventListener('click', () => _pickDoor(door));
      list.appendChild(row);
    }
    wrap.appendChild(list);
    content.appendChild(wrap);
  }

  function _linkKindFor(door) {
    return door === 'shared' ? 'shared' : 'github';
  }

  function _addStatusChip(word, kind) {
    const chip = document.createElement('span');
    chip.className = 'mp-add-chip mp-add-chip-' + (kind || 'idle');
    chip.appendChild(document.createTextNode(word));
    return chip;
  }

  function _addErrorRow(word, sentence) {
    const err = document.createElement('div');
    err.className = 'mp-add-error';
    err.setAttribute('role', 'alert');
    const chip = document.createElement('span');
    chip.className = 'mp-add-chip mp-add-chip-err';
    chip.appendChild(document.createTextNode(word));
    const text = document.createElement('span');
    text.textContent = sentence;
    err.appendChild(chip);
    err.appendChild(text);
    return err;
  }

  function _addProgressBar() {
    const track = document.createElement('div');
    track.className = 'mp-add-progress';
    track.setAttribute('role', 'progressbar');
    track.setAttribute('aria-label', 'Installing');
    const fill = document.createElement('i');
    track.appendChild(fill);
    return track;
  }

  function _renderLinkStep(content) {
    const flow = _addFlow;
    if (flow.status === 'done') {
      _addBack(content);
      _renderDoneCard(content, flow.doneName);
      return;
    }
    const shared = _linkKindFor(flow.door) === 'shared';
    const meta = shared
      ? {
          title: 'Shared with you',
          sub: 'Paste the link someone sent you.',
          label: 'Share link',
          placeholder: 'ai-gator-skill://…',
          notRecognised: "That isn't a Gator share link. It starts with ai-gator-skill://",
        }
      : {
          title: 'GitHub link',
          sub: 'A skill or plugin from a repo or folder on GitHub.',
          label: 'GitHub link',
          placeholder: 'https://github.com/owner/repo/tree/main/my-skill-or-plugin',
          notRecognised: "That isn't a GitHub link. Paste the address of a repo or folder.",
        };

    _addBack(content);
    const wrap = document.createElement('div');
    wrap.className = 'mp-add-step';
    const head = document.createElement('div');
    head.className = 'mp-add-head';
    const h = document.createElement('div');
    h.className = 'mp-add-title';
    h.textContent = meta.title;
    const p = document.createElement('div');
    p.className = 'mp-add-sub';
    p.textContent = meta.sub;
    head.appendChild(h);
    head.appendChild(p);
    wrap.appendChild(head);

    const field = document.createElement('div');
    field.className = 'mp-add-field';
    const lbl = document.createElement('label');
    lbl.textContent = meta.label;
    field.appendChild(lbl);

    const row = document.createElement('div');
    row.className = 'mp-add-row';
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'mp-add-link-input';
    input.placeholder = meta.placeholder;
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('spellcheck', 'false');
    input.value = flow.url || '';
    input.disabled = _addBusy(flow);
    if (flow.error) input.setAttribute('aria-invalid', 'true');

    const reviewBtn = document.createElement('button');
    reviewBtn.type = 'button';
    const cardUp = flow.status === 'ready' || flow.status === 'failed' || _addBusy(flow);
    reviewBtn.className = cardUp ? 'btn-secondary' : 'btn-primary';
    reviewBtn.textContent = flow.status === 'checking' ? 'Checking…' : 'Review';
    reviewBtn.disabled =
      flow.status === 'checking' || _addBusy(flow) || !String(input.value).trim();
    input.addEventListener('input', () => {
      flow.url = input.value;
      reviewBtn.disabled = !String(input.value).trim();
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !reviewBtn.disabled) {
        e.preventDefault();
        _reviewLink();
      }
    });
    if (shared) {
      // Reuse #134's paste trimming so a whole message becomes just the link.
      input.addEventListener('paste', (e) => {
        const pasted = e.clipboardData ? e.clipboardData.getData('text') : '';
        const sharing = window.SkillSharing;
        const link =
          sharing && typeof sharing.extractLink === 'function' ? sharing.extractLink(pasted) : '';
        if (!link) return;
        e.preventDefault();
        input.value = link;
        flow.url = link;
        reviewBtn.disabled = false;
      });
    }
    reviewBtn.addEventListener('click', () => _reviewLink());
    row.appendChild(input);
    row.appendChild(reviewBtn);
    field.appendChild(row);

    if (flow.error) field.appendChild(_addErrorRow(flow.error, flow.message));
    else if (flow.status === 'checking') {
      const wait = document.createElement('div');
      wait.className = 'mp-add-wait';
      wait.appendChild(_addStatusChip('Checking the link', 'idle mp-add-pulse'));
      field.appendChild(wait);
    }
    wrap.appendChild(field);

    if (cardUp) _renderReviewCard(wrap, flow);
    content.appendChild(wrap);
  }

  function _renderReviewCard(host, flow) {
    const body = flow.preview || {};
    const card = document.createElement('div');
    card.className = 'mp-add-review';

    const head = document.createElement('div');
    head.className = 'mp-add-review-head';
    const tile = document.createElement('span');
    tile.className = 'mp-add-tile';
    tile.innerHTML = _ADD_ICONS.doc;
    const tx = document.createElement('span');
    const name = document.createElement('b');
    name.textContent = body.name || body.skill_id || 'Skill';
    tx.appendChild(name);
    if (body.description) {
      const desc = document.createElement('span');
      desc.textContent = body.description;
      tx.appendChild(desc);
    }
    head.appendChild(tile);
    head.appendChild(tx);
    card.appendChild(head);

    const note = document.createElement('div');
    note.className = 'mp-add-note mp-add-note-warn';
    note.appendChild(_addStatusChip('Unverified source', 'warn'));
    const warnText = document.createElement('span');
    warnText.textContent =
      'This skill can run code on your machine. Only install from sources you trust.';
    note.appendChild(warnText);
    card.appendChild(note);

    if ((body.warnings || []).includes('overwrite')) {
      const ow = document.createElement('div');
      ow.className = 'mp-add-note';
      ow.appendChild(_addStatusChip('Already installed', 'idle'));
      const owText = document.createElement('span');
      owText.textContent =
        'A skill named “' +
        (body.skill_id || 'this one') +
        '” is installed. Installing will overwrite it.';
      ow.appendChild(owText);
      card.appendChild(ow);
    }
    if (body.orphans && body.orphans.length) {
      card.appendChild(_addOrphanChoice(flow, body.orphans));
    }

    const fileCount = body.files_count || (body.files || []).length || 0;
    const kb = Math.max(1, Math.round((body.total_size || 0) / 1024));
    const meta = document.createElement('div');
    meta.className = 'mp-add-meta';
    meta.textContent =
      'Will install · Community, unverified · ' +
      fileCount +
      ' file' +
      (fileCount === 1 ? '' : 's') +
      ', ' +
      kb +
      ' KB';
    card.appendChild(meta);

    const paths = (body.files || [])
      .map((f) => (typeof f === 'string' ? f : f.path))
      .filter(Boolean);
    if (paths.length) {
      const files = document.createElement('ul');
      files.className = 'mp-add-files';
      paths.forEach((pth) => {
        const li = document.createElement('li');
        li.textContent = pth;
        files.appendChild(li);
      });
      card.appendChild(files);
    }

    const busy = _addBusy(flow);
    const installing = flow.status === 'installing';
    const failed = flow.status === 'failed';

    const trust = document.createElement('label');
    trust.className = 'mp-add-trust';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = busy || failed || !!flow.trusted;
    cb.disabled = busy;
    trust.appendChild(cb);
    trust.appendChild(document.createTextNode(' I trust this source'));
    card.appendChild(trust);

    if (installing) {
      const wait = document.createElement('div');
      wait.className = 'mp-add-wait';
      wait.setAttribute('role', 'status');
      wait.appendChild(_addStatusChip('Installing', 'idle mp-add-pulse'));
      card.appendChild(wait);
      card.appendChild(_addProgressBar());
    }
    if (failed) card.appendChild(_addErrorRow('Install failed', flow.installError));

    const actions = document.createElement('div');
    actions.className = 'mp-add-actions';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn-secondary';
    cancel.textContent = 'Cancel';
    cancel.disabled = busy;
    cancel.addEventListener('click', () => {
      if (busy) return;
      _resetAddFlow(null);
      _redrawAdd();
    });
    const install = document.createElement('button');
    install.type = 'button';
    install.className = 'btn-primary';
    install.textContent = installing
      ? 'Installing…'
      : busy
        ? 'Waiting for approval'
        : failed
          ? 'Try again'
          : 'Install';
    const refreshInstall = () => {
      install.disabled = busy ? true : !(cb.checked && _orphanReady(flow, body));
    };
    refreshInstall();
    cb.addEventListener('change', () => {
      flow.trusted = cb.checked;
      refreshInstall();
    });
    install.addEventListener('click', () => {
      if (install.disabled || busy) return;
      _installFromReview();
    });
    actions.appendChild(cancel);
    actions.appendChild(install);
    card.appendChild(actions);

    host.appendChild(card);
  }

  function _orphanReady(flow, body) {
    if (!(body.orphans && body.orphans.length)) return true;
    return !!flow.orphan;
  }

  function _addOrphanChoice(flow, orphans) {
    const box = document.createElement('div');
    box.className = 'mp-add-orphans';
    const b = document.createElement('b');
    b.textContent = 'Files the new version no longer has';
    box.appendChild(b);
    const list = document.createElement('ul');
    list.className = 'mp-add-files mp-add-orphan-list';
    orphans.forEach((fileName) => {
      const li = document.createElement('li');
      li.textContent = fileName;
      list.appendChild(li);
    });
    box.appendChild(list);
    const mk = (value, label) => {
      const wrap = document.createElement('label');
      const r = document.createElement('input');
      r.type = 'radio';
      r.name = 'mp-add-orphan';
      r.value = value;
      r.checked = flow.orphan === value;
      r.disabled = _addBusy(flow);
      r.addEventListener('change', () => {
        flow.orphan = value;
        _redrawAdd();
      });
      wrap.appendChild(r);
      wrap.appendChild(document.createTextNode(' ' + label));
      return wrap;
    };
    box.appendChild(mk('keep', 'Keep them on disk'));
    box.appendChild(mk('delete', 'Delete them'));
    return box;
  }

  function _renderDoneCard(content, name) {
    const flow = _addFlow;
    const card = document.createElement('div');
    card.className = 'mp-add-done';
    const head = document.createElement('div');
    head.className = 'mp-add-review-head';
    const tile = document.createElement('span');
    tile.className = 'mp-add-tile mp-add-tile-ok';
    tile.innerHTML = _ADD_ICONS.check;
    const tx = document.createElement('span');
    const b = document.createElement('b');
    b.textContent = name || flow.doneSkillId || 'Skill';
    tx.appendChild(b);
    const chip = document.createElement('span');
    chip.className = 'mp-add-chip mp-add-chip-ok';
    chip.appendChild(document.createTextNode('Installed'));
    tx.appendChild(chip);
    head.appendChild(tile);
    head.appendChild(tx);
    card.appendChild(head);

    const p = document.createElement('p');
    p.textContent = 'Ready to use. Type / in chat to pick it.';
    card.appendChild(p);

    const actions = document.createElement('div');
    actions.className = 'mp-add-actions';
    const another = document.createElement('button');
    another.type = 'button';
    another.className = 'btn-secondary';
    another.textContent = 'Add another';
    another.dataset.addAction = 'add-another';
    another.addEventListener('click', () => {
      _resetAddFlow(null);
      _redrawAdd();
    });
    const view = document.createElement('button');
    view.type = 'button';
    view.className = 'btn-primary';
    view.textContent = 'View in Installed';
    view.dataset.addAction = 'view-installed';
    view.addEventListener('click', () => {
      _pendingHighlight = flow.doneSkillId || null;
      _resetAddFlow(null);
      _switchTab('installed');
    });
    actions.appendChild(another);
    actions.appendChild(view);
    card.appendChild(actions);
    content.appendChild(card);
  }

  function _renderFileStep(content) {
    const flow = _addFlow;
    if (flow.status === 'done') {
      _addBack(content);
      _renderDoneCard(content, flow.doneName);
      return;
    }
    _addBack(content);
    const wrap = document.createElement('div');
    wrap.className = 'mp-add-step';
    const head = document.createElement('div');
    head.className = 'mp-add-head';
    const h = document.createElement('div');
    h.className = 'mp-add-title';
    h.textContent = 'File or folder';
    const p = document.createElement('div');
    p.className = 'mp-add-sub';
    p.textContent = 'A .zip, .skill or folder on this computer.';
    head.appendChild(h);
    head.appendChild(p);
    wrap.appendChild(head);

    if (flow.status === 'installing') {
      const busy = document.createElement('div');
      busy.className = 'mp-add-wait';
      busy.setAttribute('role', 'status');
      busy.appendChild(_addStatusChip('Installing', 'idle mp-add-pulse'));
      if (flow.pickedName) busy.appendChild(document.createTextNode(' ' + flow.pickedName));
      wrap.appendChild(busy);
      wrap.appendChild(_addProgressBar());
    } else {
      const btns = document.createElement('div');
      btns.className = 'mp-add-btns';
      const zip = document.createElement('button');
      zip.type = 'button';
      zip.className = 'btn-secondary';
      const waiting = flow.status === 'approving';
      zip.textContent =
        waiting && flow.pickedKind === 'zip' ? 'Waiting for approval' : 'Choose file';
      zip.disabled = waiting;
      zip.addEventListener('click', () => _installLocalPicked('zip'));
      const folder = document.createElement('button');
      folder.type = 'button';
      folder.className = 'btn-secondary';
      folder.textContent =
        waiting && flow.pickedKind === 'folder' ? 'Waiting for approval' : 'Choose folder';
      folder.disabled = waiting;
      folder.addEventListener('click', () => _installLocalPicked('folder'));
      btns.appendChild(zip);
      btns.appendChild(folder);
      wrap.appendChild(btns);
    }
    if (flow.error) wrap.appendChild(_addErrorRow(flow.error, flow.message));
    content.appendChild(wrap);
  }

  function _writeReady(saved) {
    return !!(saved && saved.name.trim() && saved.instructions.trim());
  }

  function _chooseWriteFile(saved) {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.md,text/markdown';
    input.addEventListener('change', () => {
      const file = input.files && input.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = (e) => {
        saved.instructions = String(e.target.result || '');
        saved.fileName = file.name;
        _redrawAdd();
      };
      reader.readAsText(file);
    });
    input.click();
  }

  function _renderWriteStep(content) {
    const flow = _addFlow;
    if (flow.status === 'done') {
      _addBack(content);
      _renderDoneCard(content, flow.doneName);
      return;
    }
    _addBack(content);
    const wrap = document.createElement('div');
    wrap.className = 'mp-add-step';
    const head = document.createElement('div');
    head.className = 'mp-add-head';
    const h = document.createElement('div');
    h.className = 'mp-add-title';
    h.textContent = 'Write your own';
    const p = document.createElement('div');
    p.className = 'mp-add-sub';
    p.textContent = 'Describe what it should do in plain words. No code needed.';
    head.appendChild(h);
    head.appendChild(p);
    wrap.appendChild(head);

    const saved = flow.form || (flow.form = { name: '', description: '', instructions: '' });

    const saveBtn = document.createElement('button');
    saveBtn.type = 'button';
    saveBtn.className = 'btn-primary';
    saveBtn.textContent = 'Save skill';
    saveBtn.disabled = !_writeReady(saved);
    saveBtn.addEventListener('click', () => _writeSkill(saved));

    const mkField = (key, label, placeholder, isArea) => {
      const fld = document.createElement('div');
      fld.className = 'mp-add-field';
      const lbl = document.createElement('label');
      lbl.textContent = label;
      fld.appendChild(lbl);
      const inp = document.createElement(isArea ? 'textarea' : 'input');
      inp.className = 'mp-add-input';
      inp.dataset.addField = key;
      inp.placeholder = placeholder;
      inp.value = saved[key] || '';
      inp.addEventListener('input', () => {
        saved[key] = inp.value;
        saveBtn.disabled = !_writeReady(saved);
      });
      fld.appendChild(inp);
      return fld;
    };
    wrap.appendChild(mkField('name', 'Name', 'Weekly status update', false));
    wrap.appendChild(mkField('description', 'Description', 'One line on what it does', false));

    const instrFld = document.createElement('div');
    instrFld.className = 'mp-add-field';
    const lh = document.createElement('div');
    lh.className = 'mp-add-field-head';
    const instrLbl = document.createElement('label');
    instrLbl.textContent = 'Instructions';
    const swap = document.createElement('button');
    swap.type = 'button';
    swap.className = 'mp-add-link';
    swap.textContent = saved.upload ? 'Type instead' : 'Upload a .md file instead';
    swap.addEventListener('click', () => {
      saved.upload = !saved.upload;
      _redrawAdd();
    });
    lh.appendChild(instrLbl);
    lh.appendChild(swap);
    instrFld.appendChild(lh);

    if (saved.upload) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn-secondary';
      btn.textContent = 'Choose file';
      btn.addEventListener('click', () => _chooseWriteFile(saved));
      instrFld.appendChild(btn);
      if (saved.fileName) {
        const note = document.createElement('div');
        note.className = 'mp-add-meta';
        note.textContent = saved.fileName;
        instrFld.appendChild(note);
      }
    } else {
      const area = document.createElement('textarea');
      area.className = 'mp-add-input mp-add-textarea';
      area.rows = 6;
      area.dataset.addField = 'instructions';
      area.placeholder =
        'When I ask for a status update, look at my calendar and sent mail for the week and…';
      area.value = saved.instructions || '';
      area.addEventListener('input', () => {
        saved.instructions = area.value;
        saveBtn.disabled = !_writeReady(saved);
      });
      instrFld.appendChild(area);
    }
    wrap.appendChild(instrFld);

    const actions = document.createElement('div');
    actions.className = 'mp-add-actions mp-add-actions-start';
    actions.appendChild(saveBtn);
    wrap.appendChild(actions);

    if (flow.error) wrap.appendChild(_addErrorRow(flow.error, flow.message));
    content.appendChild(wrap);
  }

  async function _reviewLink() {
    const flow = _addFlow;
    if (!flow || flow.status === 'checking' || _addBusy(flow)) return;
    const url = String(flow.url || '').trim();
    const kind = _linkKindFor(flow.door);
    const hadError = !!flow.error;
    flow.error = '';
    flow.message = '';
    flow.preview = null;
    flow.trusted = false;
    flow.orphan = '';
    if (!url) {
      flow.error = 'Not recognised';
      flow.message =
        kind === 'shared'
          ? "That isn't a Gator share link. It starts with ai-gator-skill://"
          : "That isn't a GitHub link. Paste the address of a repo or folder.";
      _redrawAdd();
      return;
    }
    if (kind === 'shared') {
      // #134 owns the shared-link review and install; hand the link to it.
      const notice = { textContent: '' };
      _reviewSharedLink(url, notice);
      if (notice.textContent) {
        const sharing = window.SkillSharing;
        const unavailable = !sharing || typeof sharing.openLinkReview !== 'function';
        flow.error = unavailable ? "Can't open" : 'Not recognised';
        flow.message = unavailable
          ? notice.textContent
          : "That isn't a Gator share link. It starts with ai-gator-skill://";
      }
      if (hadError || flow.error) _redrawAdd();
      return;
    }
    flow.status = 'checking';
    _redrawAdd();
    let out;
    try {
      out = await _postJson('/api/marketplace/preview', { url });
    } catch (e) {
      flow.status = '';
      flow.error = "Can't open";
      flow.message = "We couldn't open that link. Check that the repo is public.";
      _redrawAdd();
      return;
    }
    const body = (out && out.body) || {};
    if (!out || !out.resp || !out.resp.ok) {
      flow.status = '';
      if (/^https?:\/\/github\.com\//i.test(url)) {
        flow.error = "Can't open";
        flow.message = "We couldn't open that link. Check that the repo is public.";
      } else {
        flow.error = 'Not recognised';
        flow.message = "That isn't a GitHub link. Paste the address of a repo or folder.";
      }
      _redrawAdd();
      return;
    }
    if (body.is_plugin) {
      // Plugin bundles keep today's consent dialog, not this card.
      flow.status = '';
      _redrawAdd();
      _showUrlPluginConsentModal(body, url);
      return;
    }
    flow.preview = body;
    flow.orphan = body.orphans && body.orphans.length ? 'keep' : '';
    flow.status = 'ready';
    _redrawAdd();
  }

  function _addInstallResult(flow, out, body) {
    const data = (out && out.body) || {};
    const ok = out && out.resp && out.resp.ok && data.ok !== false && !data.consent_required;
    if (!ok) {
      flow.status = 'failed';
      // Design Head call (d): the route's detail is the one sentence, verbatim.
      flow.installError =
        data && data.detail !== undefined ? String(data.detail) : _errorMessage(data);
      _redrawAdd();
      return;
    }
    const skillId = data.skill_id || body.skill_id || '';
    const name = body.name || skillId || 'Skill';
    _markInstalledSkill(skillId, name);
    if (typeof window.registerUserSkill === 'function' && skillId) {
      window.registerUserSkill(skillId, name, 'Community');
    }
    if (data.tools_error || (data.mcp_compatibility_warnings || []).length) {
      _handleInstallOutcome(true, data, { id: skillId, name, tier: 'Community' });
    }
    flow.status = 'done';
    flow.doneSkillId = skillId;
    flow.doneName = name;
    _redrawAdd();
  }

  async function _installFromReview() {
    const flow = _addFlow;
    if (!flow || _addBusy(flow) || flow.status === 'done') return;
    const body = flow.preview || {};
    const url = String(flow.url || '').trim();
    flow.status = 'approving';
    flow.installError = '';
    _redrawAdd();

    const payload = { skill_id: body.skill_id, install_url: url, tier: 'Community' };
    if (flow.orphan) payload.orphan_resolution = flow.orphan;
    let out;
    try {
      out = await _postWithApproval(
        '/api/marketplace/install',
        payload,
        'Install “' + (body.name || body.skill_id || 'skill') + '”?',
        'Install',
        () => {
          flow.status = 'installing';
          _redrawAdd();
        },
      );
    } catch (e) {
      flow.status = 'failed';
      flow.installError = e && e.message ? e.message : 'Network error';
      _redrawAdd();
      return;
    }
    if (out.cancelled) {
      flow.status = 'ready';
      _redrawAdd();
      return;
    }
    return _addInstallResult(flow, out, body);
  }

  function _addLocalResult(flow, out, picked) {
    const data = (out && out.body) || {};
    const ok = out && out.resp && out.resp.ok && data.ok !== false && !data.consent_required;
    if (!ok) {
      const raw = data && data.detail !== undefined ? String(data.detail) : _errorMessage(data);
      flow.status = '';
      if (/No SKILL\.md/i.test(raw)) {
        flow.error = 'Not a skill';
        flow.message = "We couldn't find a SKILL.md in that. A skill folder has one at its top.";
      } else {
        flow.error = 'Install failed';
        flow.message = raw;
      }
      _redrawAdd();
      return;
    }
    const skillId = data.skill_id || '';
    const name = picked.name || skillId || 'Skill';
    _markInstalledSkill(skillId, name);
    if (typeof window.registerUserSkill === 'function' && skillId) {
      window.registerUserSkill(skillId, name, 'Community');
    }
    if (data.tools_error) {
      _handleInstallOutcome(true, data, { id: skillId, name, tier: 'Community' });
    }
    flow.status = 'done';
    flow.doneSkillId = skillId;
    flow.doneName = name;
    _redrawAdd();
  }

  async function _installLocalPicked(kind) {
    const flow = _addFlow;
    if (!flow || _addBusy(flow)) return;
    flow.error = '';
    flow.message = '';
    let picked;
    try {
      picked = await window.gatorShell.pickLocalSkill(kind);
    } catch (e) {
      flow.error = "Can't open";
      flow.message = 'Could not open file dialog: ' + e.message;
      _redrawAdd();
      return;
    }
    if (!picked || picked.cancelled) return;
    flow.pickedName = picked.name || '';
    flow.pickedKind = kind;
    flow.status = 'approving';
    _redrawAdd();
    const payload = { kind: picked.kind, name: picked.name || '' };
    if (picked.kind === 'zip') payload.b64 = picked.b64;
    else payload.files = picked.files || [];

    let out;
    try {
      out = await _postWithApproval(
        '/api/marketplace/install-local',
        payload,
        'Install “' + (picked.name || 'skill') + '”?',
        'Install',
        () => {
          flow.status = 'installing';
          _redrawAdd();
        },
      );
    } catch (e) {
      flow.status = '';
      flow.error = 'Install failed';
      flow.message = e && e.message ? e.message : 'Network error';
      _redrawAdd();
      return;
    }
    if (out.cancelled) {
      flow.status = '';
      _redrawAdd();
      return;
    }
    return _addLocalResult(flow, out, picked);
  }

  async function _writeSkill(saved) {
    const flow = _addFlow;
    if (!flow || !_writeReady(saved)) return;
    flow.status = 'installing';
    flow.error = '';
    _redrawAdd();
    let out;
    try {
      out = await _postJson('/api/marketplace/create', {
        name: saved.name.trim(),
        description: (saved.description || '').trim(),
        instructions: saved.instructions.trim(),
      });
    } catch (e) {
      flow.status = '';
      flow.error = 'Save failed';
      flow.message = e && e.message ? e.message : 'Network error';
      _redrawAdd();
      return;
    }
    const data = (out && out.body) || {};
    if (!out || !out.resp || !out.resp.ok || data.ok !== true) {
      flow.status = '';
      flow.error = 'Save failed';
      flow.message = data.detail !== undefined ? String(data.detail) : _errorMessage(data);
      _redrawAdd();
      return;
    }
    const skillId = data.skill_id || '';
    const name = data.display_name || saved.name.trim();
    _markInstalledSkill(skillId, name);
    if (typeof window.registerUserSkill === 'function' && skillId) {
      window.registerUserSkill(skillId, name);
    }
    flow.status = 'done';
    flow.doneSkillId = skillId;
    flow.doneName = name;
    _redrawAdd();
  }

  // Escape mirrors the Back link: inert while installing, otherwise back to the
  // picker. It never closes the pane. Registered once, in capture phase, so it
  // can pre-empt the Settings drawer's own Escape handler while a step is open.
  function _addEscape(e) {
    if (!e || e.key !== 'Escape') return false;
    if (_activeTab !== 'add' || !_addFlow) return false;
    if (typeof e.stopPropagation === 'function') e.stopPropagation();
    if (typeof e.preventDefault === 'function') e.preventDefault();
    if (!_addFlow.door) return true; // picker: still swallow, so the drawer stays up
    if (_addBusy(_addFlow)) return true; // inert while waiting or installing
    _resetAddFlow(null);
    _redrawAdd();
    return true;
  }

  function _markInstalledSkill(skillId, name) {
    if (!skillId) return;
    _pendingHighlight = skillId;
    if (!_installed.some((s) => s.id === skillId) && typeof _installed.concat === 'function') {
      _installed = _installed.concat([{ id: skillId, display_name: name, tier: 'Community' }]);
    }
    refresh();
  }

  function _applyPendingHighlight(content) {
    const id = _pendingHighlight;
    if (!id) return;
    _pendingHighlight = null;
    const row = _findInstalledRow(content, id);
    if (!row) return;
    row.classList.add('mp-installed-row-new');
  }

  function _findInstalledRow(content, skillId) {
    const rows = content.querySelectorAll('.mp-installed-row');
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].dataset && rows[i].dataset.skillId === skillId) return rows[i];
    }
    return null;
  }

  function _sharedChip(skill) {
    if (
      skill.tier !== 'Mine' ||
      !Number.isInteger(skill.published_version) ||
      skill.published_version <= 0
    ) {
      return null;
    }
    if (skill.unshared_edits === true) {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'mp-share-chip mp-share-chip-edited';
      chip.textContent = 'Shared v' + skill.published_version + ' · edited since';
      chip.title = 'You changed this skill after sharing it. Open Share to publish the changes.';
      chip.dataset.action = 'share-mine';
      chip.dataset.skillId = skill.id;
      return chip;
    }
    const chip = document.createElement('span');
    chip.className = 'mp-share-chip';
    chip.textContent = 'Shared · v' + skill.published_version;
    return chip;
  }

  function _updateButton(received, skill, updateState) {
    if (!received) return null;
    const updating = !!(updateState && updateState.status === 'update');
    const btn = document.createElement('button');
    btn.dataset.action = updating ? 'apply-update' : 'check-update';
    btn.dataset.skillId = skill.id;
    _paintUpdateButton(btn, updating, _updateBusy.has(skill.id));
    return btn;
  }

  // Idle: "Check for update" / "Update". Busy: disabled, spinner, "Checking…" / "Opening…".
  function _paintUpdateButton(btn, updating, busy) {
    btn.disabled = busy;
    btn.className = busy ? 'mp-row-btn mp-row-btn-busy' : 'mp-row-btn';
    btn.textContent = '';
    if (!busy) {
      btn.textContent = updating ? 'Update' : 'Check for update';
      return;
    }
    const spinner = document.createElement('span');
    spinner.className = 'cap-inline-spinner';
    const label = document.createElement('span');
    label.textContent = updating ? 'Opening\u2026' : 'Checking\u2026';
    btn.appendChild(spinner);
    btn.appendChild(label);
  }

  // One click on Check for update / Update. Repeat clicks are ignored until it
  // finishes; the button is restored afterwards, also when the request failed.
  async function _startUpdateAction(btn, action) {
    const skillId = btn.dataset.skillId;
    if (_updateBusy.has(skillId)) return;
    const checking = action === 'check-update';
    _updateBusy.add(skillId);
    if (checking) _pendingFocusKey = _rowButtonKey(skillId, action);
    _paintUpdateButton(btn, !checking, true);
    try {
      if (checking) {
        await _checkSharedUpdate(skillId);
      } else {
        const found = _updateStatus[skillId];
        if (found && found.link) await _reviewSharedLink(found.link);
      }
    } catch (err) {
      _showAlert('Could not open the update: ' + err.message, 'error');
    } finally {
      _updateBusy.delete(skillId);
      if (!checking && btn.isConnected) {
        // The review dialog is open on top; put the button back without moving focus.
        _paintUpdateButton(btn, true, false);
      } else {
        _render();
      }
      if (checking) _pendingFocusKey = null;
    }
  }

  function _updateNote(state) {
    if (state.status === 'update') return 'v' + state.latest + ' available';
    if (state.status === 'current') return 'Up to date';
    if (state.status === 'removed') return 'The author removed this shared skill';
    if (state.status === 'no_access') return 'You no longer have access';
    if (state.status === 'owner_changed') return 'The shared copy now belongs to someone else';
    return '';
  }

  // Asks the server whether a newer version sits in the folder this skill came
  // from. Read only; the installed copy is never touched here.
  async function _checkSharedUpdate(skillId) {
    try {
      const { resp, body } = await _getJson(
        '/api/skills/share/update-check?skill_id=' + encodeURIComponent(skillId),
      );
      if (!resp.ok || !body || !body.status) {
        _showAlert('Could not check for an update: ' + _errorMessage(body), 'error');
        return;
      }
      _updateStatus[skillId] = body;
    } catch (err) {
      _showAlert('Could not check for an update: ' + err.message, 'error');
    }
  }

  // Review a pasted share link. Nothing installs until the user clicks Install
  // in the review modal; a successful install is registered the same way the
  // local-file install is (see _pickLocalSkill).
  function _reviewSharedLink(text, errorArea) {
    if (errorArea) errorArea.textContent = '';
    const sharing = window.SkillSharing;
    if (!sharing || typeof sharing.openLinkReview !== 'function') {
      if (errorArea) errorArea.textContent = 'Sharing is not available right now.';
      return;
    }
    const link = sharing.extractLink(text);
    if (!link) {
      if (errorArea) errorArea.textContent = 'Paste the share link you were sent.';
      return;
    }
    return sharing.openLinkReview(link, {
      postJson: _postJson,
      showAlert: _showAlert,
      errorMessage: _errorMessage,
      appendPermissionList: _appendPermissionList,
      onInstalled: (result, review) => {
        // Keep a row status so the user sees "Up to date" after updating.
        _updateStatus[result.skill_id] = { status: 'current', installed: result.version };
        if (_activeTab === 'installed') {
          _pendingFocusKey = _rowButtonKey(result.skill_id, 'check-update');
        }
        const skill = {
          id: result.skill_id,
          name: (review && review.title) || result.skill_id,
          tier: 'Community',
        };
        if (typeof window.registerUserSkill === 'function') {
          window.registerUserSkill(skill.id, skill.name, skill.tier);
        }
        _handleInstallOutcome(true, result, skill);
        if (_activeTab === 'installed') _render();
        else _switchTab('installed');
      },
    });
  }

  async function _pickLocalSkill(kind, errorArea) {
    if (errorArea) errorArea.textContent = '';
    let picked;
    try {
      picked = await window.gatorShell.pickLocalSkill(kind);
    } catch (e) {
      if (errorArea) errorArea.textContent = 'Could not open file dialog: ' + e.message;
      return;
    }
    if (!picked || picked.cancelled) return;

    const payload = { kind: picked.kind, name: picked.name || '' };
    if (picked.kind === 'zip') {
      payload.b64 = picked.b64;
    } else {
      payload.files = picked.files || [];
    }

    if (errorArea) errorArea.textContent = '';
    const previewArea = document.getElementById('mp-import-preview');
    if (previewArea) {
      previewArea.classList.remove('active');
      while (previewArea.firstChild) previewArea.removeChild(previewArea.firstChild);
      const installing = document.createElement('div');
      installing.textContent = 'Installing \u201C' + (picked.name || 'skill') + '\u201D\u2026';
      installing.style.padding = '8px 0';
      previewArea.appendChild(installing);
      previewArea.classList.add('active');
    }

    try {
      const out = await _postWithApproval(
        '/api/marketplace/install-local',
        payload,
        'Install “' + (picked.name || 'skill') + '”?',
        'Install',
      );
      if (previewArea) {
        previewArea.classList.remove('active');
        while (previewArea.firstChild) previewArea.removeChild(previewArea.firstChild);
      }
      if (out.cancelled) return;
      const data = out.body || {};
      if (!out.resp.ok || !data.ok) {
        if (errorArea) errorArea.textContent = _errorMessage(data);
        return;
      }
      const skill = { id: data.skill_id, name: picked.name || data.skill_id, tier: 'Community' };
      if (!_isBundleContainer(data, skill.id) && typeof window.registerUserSkill === 'function') {
        window.registerUserSkill(skill.id, skill.name, skill.tier);
      }
      _handleInstallOutcome(true, data, skill);
      _switchTab('installed');
    } catch (e) {
      if (previewArea) {
        previewArea.classList.remove('active');
        while (previewArea.firstChild) previewArea.removeChild(previewArea.firstChild);
      }
      if (errorArea) errorArea.textContent = 'Network error: ' + e.message;
    }
  }

  async function _importFetchPreview() {
    const urlInput = document.querySelector('.mp-import-url');
    const errorArea = document.getElementById('mp-import-error');
    const previewArea = document.getElementById('mp-import-preview');
    const url = (urlInput.value || '').trim();
    errorArea.textContent = '';
    previewArea.classList.remove('active');
    while (previewArea.firstChild) previewArea.removeChild(previewArea.firstChild);
    if (!url) {
      errorArea.textContent = 'Enter a URL.';
      return;
    }

    try {
      const resp = await fetch('/api/marketplace/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url }),
      });
      const body = await resp.json();
      if (!resp.ok) {
        errorArea.textContent = body.detail || 'Preview failed.';
        return;
      }
      // P1 MVP: if the preview detected a plugin bundle (has MCP or commands),
      // show the same consent modal used for Verified catalog plugins instead
      // of the simple trust-checkbox flow.
      if (body.is_plugin) {
        _showUrlPluginConsentModal(body, url);
      } else {
        _renderImportPreview(previewArea, body, url);
        previewArea.classList.add('active');
      }
    } catch (e) {
      errorArea.textContent = 'Network error: ' + e.message;
    }
  }

  // Show the consent modal for a URL-imported plugin bundle — mirrors
  // _showVerifiedConsentModal but with an "Unverified" amber banner instead
  // of the Verified trust line. Reuses the same modal structure and a11y.
  function _showUrlPluginConsentModal(previewBody, url) {
    const prevFocus = document.activeElement;
    const titleId = 'mp-url-plugin-title-' + Date.now();
    const overlay = document.createElement('div');
    overlay.className = 'mp-modal-overlay';
    const modal = document.createElement('div');
    modal.className = 'mp-modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-labelledby', titleId);

    const title = document.createElement('div');
    title.className = 'mp-modal-title';
    title.id = titleId;
    title.textContent =
      'Review & Install Plugin (Unverified) \u2014 \u201C' + previewBody.name + '\u201D';

    const body = document.createElement('div');
    body.className = 'mp-modal-body';

    // Unverified source banner
    const unverifiedBanner = document.createElement('p');
    unverifiedBanner.className = 'mp-modal-advisory';
    unverifiedBanner.textContent =
      '\u26A0\uFE0F Unverified source \u2014 ' +
      url.replace('https://github.com/', 'github.com/').split('/tree/')[0] +
      '. Not reviewed by AI Gator. Only install from sources you trust.';
    body.appendChild(unverifiedBanner);

    // Skills + commands summary
    const caps = previewBody;
    const skillCount = caps.skill_count || 1;
    const commandCount = caps.command_count || 0;
    const summary = document.createElement('p');
    const skillStr = skillCount === 1 ? '1 skill' : skillCount + ' skills';
    const cmdStr =
      commandCount === 1 ? '1 command' : commandCount > 1 ? commandCount + ' commands' : '';
    summary.textContent =
      'This plugin bundle includes ' + skillStr + (cmdStr ? ' and ' + cmdStr + '.' : '.');
    body.appendChild(summary);

    if (caps.has_local_code) {
      const p = document.createElement('p');
      p.textContent = 'Includes Python code that AI Gator will run locally (tools.py).';
      body.appendChild(p);
    }

    if (caps.has_mcp) {
      if ((caps.mcp_servers || []).length) {
        const p = document.createElement('p');
        p.textContent = 'Runs MCP server(s) \u2014 these can execute code on your machine:';
        body.appendChild(p);
        const ul = document.createElement('ul');
        ul.className = 'mp-mcp-server-list';
        caps.mcp_servers.forEach((srv) => {
          const li = document.createElement('li');
          const secrets = srv.needs_secrets || [];
          li.textContent =
            srv.name +
            (secrets.length
              ? ' \u2014 requires setup: ' + secrets.join(', ')
              : ' \u2014 no secrets required');
          ul.appendChild(li);
        });
        body.appendChild(ul);
        if (caps.mcp_servers.some((s) => (s.needs_secrets || []).length > 0)) {
          const setupNote = document.createElement('p');
          setupNote.className = 'mp-modal-setup-note';
          setupNote.textContent =
            'After install, complete MCP setup under Settings \u2192 Connections.';
          body.appendChild(setupNote);
        }
      }
      const mcpNotice = document.createElement('p');
      mcpNotice.className = 'mp-modal-mcp-compat-notice';
      mcpNotice.textContent =
        'MCP tools will be compatibility-checked when activated. Incompatible tools may be quarantined.';
      body.appendChild(mcpNotice);
      if (caps.has_compat_risk) {
        const compatNote = document.createElement('p');
        compatNote.className = 'mp-modal-compat-risk';
        compatNote.textContent =
          '\u26A0\uFE0F This plugin\u2019s MCP manifest includes schema constructs known to cause tool quarantine. Check Settings \u2192 Connections after install.';
        body.appendChild(compatNote);
      }
    }

    const actions = document.createElement('div');
    actions.className = 'mp-modal-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'ap-card-btn';
    cancelBtn.textContent = 'Cancel';

    const _close = (cb) => {
      overlay.remove();
      document.removeEventListener('keydown', _keyHandler, true);
      if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
      if (cb) cb();
    };

    const _keyHandler = (e) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        e.preventDefault();
        _close(null);
        return;
      }
      if (e.key === 'Tab') {
        if (e.shiftKey) {
          if (document.activeElement === cancelBtn) {
            e.preventDefault();
            installBtn.focus();
          }
        } else {
          if (document.activeElement === installBtn) {
            e.preventDefault();
            cancelBtn.focus();
          }
        }
      }
    };

    cancelBtn.addEventListener('click', () => _close(null));

    const installBtn = document.createElement('button');
    installBtn.className = 'ap-card-btn primary';
    installBtn.textContent = 'Install Plugin (Unverified)';
    installBtn.addEventListener('click', () => {
      _close(null);
      _installUrlPlugin(previewBody.skill_id, url, previewBody);
    });

    actions.appendChild(cancelBtn);
    actions.appendChild(installBtn);
    modal.appendChild(title);
    modal.appendChild(body);
    modal.appendChild(actions);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);
    document.addEventListener('keydown', _keyHandler, true);
    cancelBtn.focus();
  }

  // Install a URL-imported plugin bundle after consent.
  async function _installUrlPlugin(skillId, url, previewBody) {
    const errorArea = document.getElementById('mp-import-error');
    const skill = { id: skillId, name: previewBody.name, tier: 'Unverified' };
    try {
      const out = await _postWithApproval(
        '/api/marketplace/install',
        { skill_id: skillId, install_url: url },
        'Approve “' + (previewBody.name || skillId) + '”?',
        'Approve and install',
      );
      if (out.cancelled) return;
      const data = out.body || {};
      if (!out.resp.ok || data.ok !== true) {
        if (errorArea) errorArea.textContent = _errorMessage(data);
        return;
      }
      _handleInstallOutcome(true, data, skill);
    } catch (e) {
      if (errorArea) errorArea.textContent = 'Network error: ' + e.message;
    }
  }

  function _renderImportPreview(previewArea, body, url) {
    // Skill name + description
    const head = document.createElement('div');
    const h = document.createElement('strong');
    h.textContent = body.name || body.skill_id;
    head.appendChild(h);
    if (body.description) {
      const d = document.createElement('div');
      d.style.fontSize = '12px';
      d.style.color = 'var(--text-sub, #888)';
      d.textContent = body.description;
      head.appendChild(d);
    }
    previewArea.appendChild(head);

    // Warning banner
    const warn = document.createElement('div');
    warn.className = 'mp-import-warning';
    const strong = document.createElement('strong');
    strong.textContent = '⚠️ UNVERIFIED SOURCE — ';
    warn.appendChild(strong);
    warn.appendChild(
      document.createTextNode(
        'This skill is from an unverified source. It can run code on your machine. Only install from sources you trust.',
      ),
    );
    previewArea.appendChild(warn);

    // Overwrite notice
    if ((body.warnings || []).includes('overwrite')) {
      const ow = document.createElement('div');
      ow.className = 'mp-import-warning';
      ow.textContent =
        'A skill with id "' +
        body.skill_id +
        '" is already installed. Installing will overwrite it.';
      previewArea.appendChild(ow);
    }

    // File summary
    const sizeKB = (n) => (n / 1024).toFixed(1) + ' KB';
    const fileCount = body.files_count || (body.files || []).length;
    const filesHdr = document.createElement('div');
    filesHdr.style.fontSize = '12px';
    filesHdr.textContent =
      'Will install (Community, Unverified) — ' +
      fileCount +
      ' file(s), ' +
      sizeKB(body.total_size) +
      ' total.';
    previewArea.appendChild(filesHdr);

    // Orphan section: shown only when re-importing a skill that drops files.
    if (body.orphans && body.orphans.length > 0) {
      const orphansBox = document.createElement('div');
      orphansBox.className = 'mp-import-orphans';

      const heading = document.createElement('div');
      heading.className = 'mp-import-orphans-heading';
      heading.textContent =
        '⚠ You already have this skill installed. The new version removes ' +
        body.orphans.length +
        ' file(s):';
      orphansBox.appendChild(heading);

      const ul = document.createElement('ul');
      ul.className = 'mp-import-orphans-list';
      for (const name of body.orphans) {
        const li = document.createElement('li');
        li.textContent = name;
        ul.appendChild(li);
      }
      orphansBox.appendChild(ul);

      const radioWrap = document.createElement('div');
      radioWrap.className = 'mp-import-orphans-radio';

      const makeRadio = (value, label) => {
        const wrapLabel = document.createElement('label');
        const input = document.createElement('input');
        input.type = 'radio';
        input.name = 'mp-orphan-resolution';
        input.value = value;
        wrapLabel.appendChild(input);
        wrapLabel.appendChild(document.createTextNode(' ' + label));
        return wrapLabel;
      };
      radioWrap.appendChild(makeRadio('keep', 'Keep removed files on disk'));
      radioWrap.appendChild(makeRadio('delete', 'Delete them'));
      orphansBox.appendChild(radioWrap);

      previewArea.appendChild(orphansBox);
    }

    // Trust checkbox
    const trustRow = document.createElement('label');
    trustRow.className = 'mp-import-trust';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.id = 'mp-import-trust-cb';
    trustRow.appendChild(cb);
    trustRow.appendChild(document.createTextNode('I trust this source'));
    previewArea.appendChild(trustRow);

    // Actions
    const actions = document.createElement('div');
    actions.className = 'mp-import-actions';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'mp-btn';
    cancel.textContent = 'Cancel';
    cancel.dataset.action = 'mp-import-cancel';
    const install = document.createElement('button');
    install.type = 'button';
    install.className = 'ap-card-btn primary';
    install.textContent = 'Install';
    install.disabled = true;
    install.dataset.action = 'mp-import-install';
    install.dataset.skillId = body.skill_id;
    install.dataset.url = url;
    const updateInstallEnabled = () => {
      const trustOk = cb.checked;
      const orphansRequired = body.orphans && body.orphans.length > 0;
      const radioOk =
        !orphansRequired ||
        !!previewArea.querySelector('input[name="mp-orphan-resolution"]:checked');
      install.disabled = !(trustOk && radioOk);
    };
    cb.addEventListener('change', updateInstallEnabled);
    previewArea
      .querySelectorAll('input[name="mp-orphan-resolution"]')
      .forEach((r) => r.addEventListener('change', updateInstallEnabled));
    actions.appendChild(cancel);
    actions.appendChild(install);
    previewArea.appendChild(actions);
    // Call once to set initial state (disabled when orphans exist + nothing picked).
    updateInstallEnabled();
  }

  async function _importInstall(btn) {
    const skillId = btn.dataset.skillId;
    const url = btn.dataset.url;
    btn.disabled = true;
    btn.textContent = 'Installing…';
    const orphanRadio = document.querySelector('input[name="mp-orphan-resolution"]:checked');
    const payload = { skill_id: skillId, install_url: url, tier: 'Community' };
    if (orphanRadio) {
      payload.orphan_resolution = orphanRadio.value;
    }
    try {
      const out = await _postWithApproval(
        '/api/marketplace/install',
        payload,
        'Install “' + skillId + '”?',
        'Install',
      );
      if (out.cancelled) {
        btn.disabled = false;
        btn.textContent = 'Install';
        return;
      }
      const body = out.body || {};
      if (!out.resp.ok || body.ok !== true) {
        const err = document.getElementById('mp-import-error');
        if (err) err.textContent = _errorMessage(body);
        btn.disabled = false;
        btn.textContent = 'Install';
        return;
      }
      // A skill that installed but whose tool list could not be read: reuse the shared warning.
      if (body.tools_error) {
        _handleInstallOutcome(true, body, { id: skillId, name: skillId, tier: 'Community' });
      }
      // Success → refresh installed list and switch tab
      await refresh();
      _switchTab('installed');
    } catch (e) {
      const err = document.getElementById('mp-import-error');
      if (err) err.textContent = 'Network error: ' + e.message;
      btn.disabled = false;
      btn.textContent = 'Install';
    }
  }

  // ── Actions ────────────────────────────────────────────────────────────────
  function _showInstallModal(skill, onConfirm, summary) {
    const overlay = document.createElement('div');
    overlay.className = 'mp-modal-overlay';
    const modal = document.createElement('div');
    modal.className = 'mp-modal';

    const title = document.createElement('div');
    title.className = 'mp-modal-title';
    title.textContent = 'Install \u201C' + skill.name + '\u201D?';

    const body = document.createElement('div');
    body.className = 'mp-modal-body';
    const baseWarning = document.createElement('p');
    baseWarning.textContent =
      'Only install skills from sources you trust or that have been approved by your IT admin. Skills can execute code on your machine.';
    body.appendChild(baseWarning);

    if (skill.tier === 'Community') {
      const communityWarning = document.createElement('p');
      communityWarning.className = 'mp-modal-community-warn';
      communityWarning.textContent =
        '\u26A0\uFE0F Community skill: this has not been verified by the AI Gator team. It will run with restricted permissions, but review the source before installing.';
      body.appendChild(communityWarning);
      if (skill.install_url) {
        const reviewLink = document.createElement('a');
        reviewLink.href = skill.install_url;
        reviewLink.target = '_blank';
        reviewLink.rel = 'noopener noreferrer';
        reviewLink.className = 'mp-modal-review-link';
        reviewLink.textContent = 'Review source \u2197';
        body.appendChild(reviewLink);
      }
    }

    _appendPermissionList(body, summary);

    const actions = document.createElement('div');
    actions.className = 'mp-modal-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'ap-card-btn';
    cancelBtn.textContent = 'Cancel';
    cancelBtn.addEventListener('click', () => overlay.remove());
    const installBtn = document.createElement('button');
    installBtn.className = 'ap-card-btn primary';
    installBtn.textContent = skill.tier === 'Community' ? 'Install anyway' : 'Install';
    installBtn.addEventListener('click', () => {
      overlay.remove();
      onConfirm();
    });

    actions.appendChild(cancelBtn);
    actions.appendChild(installBtn);
    modal.appendChild(title);
    modal.appendChild(body);
    modal.appendChild(actions);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);
  }

  // Shared success/failure handling for an install response \u2014 show the
  // success toast + refresh() on ok, otherwise surface the error via
  // _errorMessage(). Extracted (FIX 2, Increment 4b) so the three
  // near-identical branches inside _installVerifiedPlugin, plus _install's
  // own generic onConfirm callback below, don't each hand-roll the same
  // if/else.
  // Pure so it's unit-testable without a DOM (matches the convention already
  // established for _cardActionState/_findCollisionEntry/etc.). Derives a
  // readable dropdown label for one bundled skill id, e.g.
  // "amd-skills__local-ai-use" + pluginId "amd-skills" -> "Local Ai Use".
  function _deriveBundledSkillLabel(skillId, pluginId) {
    const prefix = pluginId + '__';
    const rest = skillId.startsWith(prefix) ? skillId.slice(prefix.length) : skillId;
    return rest.replace(/[-_]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
  }

  // A plugin that bundles skills is a container: only its namespaced skills
  // belong in the "/" menu, not a row for the plugin id itself.
  function _isBundleContainer(body, pluginId) {
    const prefix = pluginId + '__';
    return (
      Array.isArray(body && body.skill_ids) && body.skill_ids.some((id) => id.startsWith(prefix))
    );
  }

  function _mcpPartialMessage(name, mcpError, did, policyBlocked) {
    const lead = '\u201C' + name + '\u201D was ' + did + ', but ';
    const left = 'The skill\u2019s instructions are available; its server tools are not. ';
    if (policyBlocked) {
      return lead + 'your administrator\u2019s policy blocked its MCP server. ' + left;
    }
    return (
      lead +
      'its MCP server did not start (' +
      mcpError +
      '). ' +
      left +
      'To try again, fix the cause, then Disable and Enable the skill.'
    );
  }

  // ── MCP setup stepper after install (entry point B) ─────────────────────────
  // A skill/plugin install can register one or more MCP connections that still need setup (approval, keys, packages,
  // a start). Rather than send the user to Settings → Connections to finish each by hand, open the one stepping dialog
  // for the first such connection and queue the rest: each dialog's onDone opens the next. The front end never computes
  // a step: it reads each row's backend `setup` (marketplace/mcp_service.setup_steps) and opens only rows with work left.
  // With no stepper module (an older shell) or no `setup` (an older backend), nothing opens and the existing Settings
  // path is unchanged.
  function _openSetupQueue(queue, skill, onAllDone) {
    if (!queue.length) {
      if (typeof onAllDone === 'function') onAllDone();
      return;
    }
    var head = queue[0];
    var rest = queue.slice(1);
    var title = skill && skill.name ? '“' + skill.name + '” setup' : 'Server setup';
    // Advance to the next server whether this one was finished (onDone) or the user dismissed it (onClose). A closed
    // dialog must not strand the servers queued after it; each is still reachable from Settings later if skipped.
    function next() {
      if (typeof window._loadMcpConnections === 'function') window._loadMcpConnections();
      _openSetupQueue(rest, skill, onAllDone);
    }
    window.openMcpSetupStepper(head, {
      entry: 'install',
      title: title,
      onDone: next,
      onClose: next,
    });
  }

  async function _openSetupQueueForInstall(connectionIds, skill, onAllDone) {
    if (typeof window === 'undefined' || typeof window.openMcpSetupStepper !== 'function') {
      if (typeof onAllDone === 'function') onAllDone();
      return;
    }
    var rows = [];
    try {
      var resp = await fetch('/api/config/mcp');
      var data = await resp.json();
      rows = (data && data.connections) || [];
    } catch (e) {
      if (typeof onAllDone === 'function') onAllDone();
      return;
    }
    var queue = [];
    connectionIds.forEach(function (id) {
      var row = rows.find(function (c) {
        return c.id === id;
      });
      if (!row || !Array.isArray(row.setup)) return; // an older backend: leave it to Settings
      if (
        !row.setup.every(function (s) {
          return s.state === 'done';
        })
      )
        queue.push(row);
    });
    _openSetupQueue(queue, skill, onAllDone);
  }

  function _handleInstallOutcome(ok, body, skill) {
    if (ok) {
      const compatibilityWarnings = body.mcp_compatibility_warnings || [];
      const toolsError = typeof body.tools_error === 'string' ? body.tools_error : '';
      const mcpError = typeof body.mcp_error === 'string' ? body.mcp_error : '';
      if (compatibilityWarnings.length) {
        const quarantined = compatibilityWarnings.reduce(
          (total, item) => total + (item.quarantined || 0),
          0,
        );
        _showAlert(
          '\u201C' +
            skill.name +
            '\u201D installed with ' +
            quarantined +
            ' incompatible MCP tool' +
            (quarantined === 1 ? '' : 's') +
            ' quarantined. Review Settings > Connections for details.',
          'warning',
        );
      } else if (!toolsError && !mcpError) {
        _showAlert(
          '\u201C' + skill.name + '\u201D installed. AI Gator will use this skill immediately.',
          'success',
        );
      }
      if (toolsError) {
        _showAlert(
          'Installed, but the skill\u2019s tools could not be loaded: ' + toolsError,
          'warning',
        );
      }
      if (mcpError) {
        _showAlert(
          _mcpPartialMessage(skill.name, mcpError, 'imported', body.policy_blocked === true),
          'error',
        );
      }
      // Bug fix (post-milestone live testing): a claude-plugins-official
      // plugin BUNDLE's skill_ids (namespaced "{plugin_id}__{subpath}" per
      // decision #3) were never registered into the client-side
      // SKILL_REGISTRY, unlike _install()'s generic single-skill path above
      // (which calls registerUserSkill for its one skill.id). Server-side
      // registration (SKILL_PROMPTS via shared.load_installed_skill_prompts)
      // already worked correctly, so the model could still use these skills
      // via natural language \u2014 but the "/" compose-bar dropdown never
      // learned about them without a full page reload.
      if (Array.isArray(body.skill_ids) && typeof window.registerUserSkill === 'function') {
        body.skill_ids.forEach((id) => {
          window.registerUserSkill(id, _deriveBundledSkillLabel(id, skill.id), skill.tier);
        });
      }
      // Decision #12 (2026-08-07 milestone, Increment 4b): a
      // claude-plugins-official install response now carries `commands`
      // (name/description/plugin_id, backend-enriched from COMMAND_REGISTRY
      // in routes/marketplace.py) so a freshly installed plugin's commands
      // show up in the "/" compose-bar dropdown immediately.
      if (Array.isArray(body.commands) && typeof window.registerPluginCommand === 'function') {
        body.commands.forEach((c) =>
          window.registerPluginCommand(c.name, c.description, c.plugin_id),
        );
      }
      refresh();
      // If the plugin registered MCP connections, reload the MCP connections
      // panel so the new connection appears immediately, then finish each
      // server's setup in the one stepping dialog (instead of sending the user
      // to Settings to do it by hand). With no stepper module the reload alone
      // is the existing behaviour.
      if (Array.isArray(body.mcp_connection_ids) && body.mcp_connection_ids.length > 0) {
        if (typeof window._loadMcpConnections === 'function') window._loadMcpConnections();
        _openSetupQueueForInstall(body.mcp_connection_ids, skill, function () {});
      }
    } else {
      _showAlert('Install failed: ' + _errorMessage(body), 'error');
    }
  }

  async function _install(skill, btn) {
    // claude-plugins-official entries go through the server-enforced consent
    // gate (decision #7) instead of the generic single-call install below \u2014
    // see _installVerifiedPlugin. coding_hard entries never reach here (the
    // card renders "Use the Coding Agent" instead of an Install button).
    if (skill.source === 'claude-plugins-official') {
      _installVerifiedPlugin(skill, btn);
      return;
    }
    const payload = {
      skill_id: skill.id,
      skill_md: '',
      version: skill.version || '1.0',
      tier: skill.tier,
      install_url: skill.install_url || '',
    };
    let first;
    try {
      first = await _postJson('/api/marketplace/install', payload);
    } catch (err) {
      _showAlert('Install error: ' + err.message, 'error');
      return;
    }
    const body = first.body || {};
    if (!first.resp.ok || !body.consent_required) {
      _handleInstallOutcome(first.resp.ok && body.ok === true, body, skill);
      return;
    }
    _showInstallModal(
      skill,
      async () => {
        try {
          const second = await _postJson(
            '/api/marketplace/install',
            _consentPayload(payload, body),
          );
          const data = second.body || {};
          const ok = second.resp.ok && data.ok === true;
          if (
            ok &&
            !_isBundleContainer(data, skill.id) &&
            typeof window.registerUserSkill === 'function'
          ) {
            window.registerUserSkill(skill.id, skill.name, skill.tier);
          }
          _handleInstallOutcome(ok, data, skill);
        } catch (err) {
          _showAlert('Install error: ' + err.message, 'error');
        }
      },
      body.summary,
    );
  }

  // \u2500\u2500 claude-plugins-official install (decisions #7/#8/#10, Increment 4) \u2500\u2500\u2500\u2500
  // Two-step consent flow against the SAME /api/marketplace/install route the
  // generic path uses: the first call (no consent) returns a read-only
  // capabilities preview (nothing installed); the second call (consent=true,
  // pinned_ref echoed back) performs the real install pinned to exactly what
  // was previewed (TOCTOU fix, see routes/marketplace.py).
  async function _installVerifiedPlugin(skill, btn) {
    // FIX 1 (Increment 4b) \u2014 de-dup guard: a second click on this skill's
    // Install button (or a second call for any other reason) while a flow
    // is already in progress is a no-op. Real double-clicks are also
    // stopped by the native `disabled` attribute set just below, but the
    // Set-based lock is the source of truth (and what's unit-testable).
    if (!_tryAcquireInstallLock(_pendingVerifiedInstalls, skill.id)) return;

    const originalText = btn ? btn.textContent : null;
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Installing\u2026';
    }
    // Clears the lock and restores the button (only if it's still on the
    // page \u2014 the pane may have re-rendered or the user navigated away
    // during one of the awaits below) on every exit path: success, error,
    // network failure, or the user cancelling the consent modal.
    const _release = () => {
      _pendingVerifiedInstalls.delete(skill.id);
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = originalText;
      }
    };

    let resp, body;
    try {
      const first = await _postJson('/api/marketplace/install', { skill_id: skill.id });
      resp = first.resp;
      body = first.body || {};
    } catch (err) {
      _showAlert('Network error: ' + err.message, 'error');
      _release();
      return;
    }

    if (!resp.ok) {
      // Covers the 403 not_installable (coding_hard) shape, whose `detail`
      // is an object ({error, message, coding_class}) \u2014 _errorMessage
      // extracts `.message` instead of rendering "[object Object]".
      _handleInstallOutcome(false, body, skill);
      _release();
      return;
    }

    if (!body.consent_required) {
      // Defensive \u2014 the no-consent call should always come back as a
      // preview, never an immediate install. If the server ever changes
      // that, don't silently misreport it as a plain failure.
      _handleInstallOutcome(body.ok === true, body, skill);
      _release();
      return;
    }

    // Stale-context guard (FIX 1): the preview fetch above can legitimately
    // take a few seconds. If the user has navigated away from the
    // marketplace pane (or it re-rendered) in that time, the triggering
    // button is no longer attached to the document \u2014 skip popping the
    // consent modal on top of whatever they're looking at now.
    if (btn && !btn.isConnected) {
      _release();
      return;
    }

    // Collision detection (decision #10) \u2014 best-effort client-side
    // approximation. See _showVerifiedConsentModal's comment for the caveat:
    // this only catches the case where the exact catalog id already exists
    // as an installed skill from a different source (the decision's own
    // motivating example, e.g. "frontend-design" in both Community and
    // Verified) \u2014 a multi-skill bundle's namespaced sub-skill ids aren't
    // knowable client-side before install, so a bundle-internal collision
    // wouldn't be caught here. A fully accurate check would need a new
    // backend endpoint exposing resolved sub-skill ids pre-install, which is
    // out of scope for this increment. See _findCollisionEntry for the
    // Native / claude-plugins-official exclusion rationale.
    const collisionEntry = _findCollisionEntry(skill, _installed);

    _showVerifiedConsentModal(
      skill,
      body,
      collisionEntry,
      async () => {
        let resp2, body2;
        try {
          const second = await _postJson(
            '/api/marketplace/install',
            _consentPayload({ skill_id: skill.id }, body),
          );
          resp2 = second.resp;
          body2 = second.body || {};
        } catch (err) {
          _showAlert('Install error: ' + err.message, 'error');
          _release();
          return;
        }
        _handleInstallOutcome(resp2.ok && body2.ok === true, body2, skill);
        _release();
      },
      _release,
    );
  }

  // Consent dialog (decision #7) — names what will execute before any
  // third-party code runs: skill count, local code execution, MCP servers
  // (flagging which need secrets), plus a collision warning (decision #10)
  // when applicable.
  //
  // Accessibility (P0 a11y fix):
  //   - modal has role="dialog", aria-modal="true", aria-labelledby pointing
  //     at the title element.
  //   - focus is moved into the dialog (Cancel button) on open, and restored
  //     to the element that was focused before the dialog opened on close.
  //   - Escape closes the dialog (calls onCancel), captured in the capture
  //     phase so it doesn't bubble to a parent Escape handler.
  //   - The modal title has a unique id for aria-labelledby.
  function _showVerifiedConsentModal(skill, previewBody, collisionEntry, onConfirm, onCancel) {
    const caps = previewBody.capabilities || {};
    const prevFocus = document.activeElement;

    const titleId = 'mp-consent-title-' + Date.now();

    const overlay = document.createElement('div');
    overlay.className = 'mp-modal-overlay';

    const modal = document.createElement('div');
    modal.className = 'mp-modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-labelledby', titleId);

    const title = document.createElement('div');
    title.className = 'mp-modal-title';
    title.id = titleId;
    title.textContent = 'Review & Install Plugin \u2014 \u201C' + skill.name + '\u201D';

    const body = document.createElement('div');
    body.className = 'mp-modal-body';

    if (collisionEntry) {
      const warn = document.createElement('p');
      warn.className = 'mp-modal-community-warn';
      warn.textContent =
        '\u26A0\uFE0F "' +
        skill.id +
        '" is already installed from ' +
        (collisionEntry.tier || 'another source') +
        '. Installing this Verified plugin will replace it.';
      body.appendChild(warn);
    }

    // Coding Agent advisory for soft-coding plugins (installable but works better
    // in OpenCode — decision #8, 2026-08-07 milestone).
    if (skill.coding_class === 'coding_soft') {
      const advisory = document.createElement('p');
      advisory.className = 'mp-coding-advisory mp-modal-advisory';
      advisory.textContent =
        '\u2139\uFE0F This plugin is repo-oriented and works best in the Coding Agent (OpenCode). ' +
        'You can still install it here for chat use.';
      body.appendChild(advisory);
    }

    const skillCount = caps.skill_count || 1;
    const commandCount = caps.command_count || 0;
    const summary = document.createElement('p');
    const skillStr = skillCount === 1 ? '1 skill' : skillCount + ' skills';
    const cmdStr =
      commandCount === 1 ? '1 command' : commandCount > 1 ? commandCount + ' commands' : '';
    summary.textContent =
      'This plugin bundle includes ' + skillStr + (cmdStr ? ' and ' + cmdStr + '.' : '.');
    body.appendChild(summary);

    if (caps.has_local_code) {
      const p = document.createElement('p');
      p.textContent = 'Includes Python code that AI Gator will run locally (tools.py).';
      body.appendChild(p);
    }

    if (caps.has_mcp) {
      // Server-specific details only when the preview resolved server entries.
      // A plugin can have has_mcp=true but an empty mcp_servers list (e.g.
      // its .mcp.json could not be fully parsed at preview time). The generic
      // compatibility notice below is shown regardless.
      if ((caps.mcp_servers || []).length) {
        const p = document.createElement('p');
        p.textContent = 'Runs MCP server(s) \u2014 these can execute code on your machine:';
        body.appendChild(p);
        const ul = document.createElement('ul');
        ul.className = 'mp-mcp-server-list';
        caps.mcp_servers.forEach((srv) => {
          const li = document.createElement('li');
          const secrets = srv.needs_secrets || [];
          li.textContent =
            srv.name +
            (secrets.length
              ? ' \u2014 requires setup: ' + secrets.join(', ')
              : ' \u2014 no secrets required');
          ul.appendChild(li);
        });
        body.appendChild(ul);
        if (caps.mcp_servers.some((s) => (s.needs_secrets || []).length > 0)) {
          const setupNote = document.createElement('p');
          setupNote.className = 'mp-modal-setup-note';
          setupNote.textContent =
            typeof window !== 'undefined' && typeof window.openMcpSetupStepper === 'function'
              ? "You'll finish its setup right after install."
              : 'After install, complete MCP setup under Settings \u2192 Connections to activate the full plugin.';
          body.appendChild(setupNote);
        }
      }

      // Generic MCP compatibility notice — shown whenever has_mcp is true,
      // regardless of whether mcp_servers parsed non-empty. Real MCP tool
      // schemas arrive from the server's tools/list response only after
      // install (not from the plugin's static JSON files). Plugins like Slack
      // and Atlassian ship no inline schemas, so a non-empty mcp_servers list
      // is not required to trigger this — has_mcp=true is the right signal.
      const mcpCompatNotice = document.createElement('p');
      mcpCompatNotice.className = 'mp-modal-mcp-compat-notice';
      mcpCompatNotice.textContent =
        'MCP tools will be compatibility-checked when activated. ' +
        'Incompatible tools may be quarantined.';
      body.appendChild(mcpCompatNotice);

      // Stronger warning when static analysis of the plugin's JSON manifests
      // found schema constructs known to cause quarantine — in addition to the
      // generic notice above, not a replacement for it.
      if (caps.has_compat_risk) {
        const compatNote = document.createElement('p');
        compatNote.className = 'mp-modal-compat-risk';
        compatNote.textContent =
          '\u26A0\uFE0F This plugin\u2019s MCP manifest includes schema constructs that are known ' +
          'to cause tool quarantine (e.g. draft-04 schema keywords). ' +
          'Check Settings \u2192 Connections after install.';
        body.appendChild(compatNote);
      }
    }

    _appendPermissionList(body, previewBody.summary);

    const trust = document.createElement('p');
    trust.textContent =
      'Part of Anthropic\u2019s curated marketplace, but not reviewed by AI Gator. Only install plugins you trust.';
    body.appendChild(trust);

    const actions = document.createElement('div');
    actions.className = 'mp-modal-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'ap-card-btn';
    cancelBtn.textContent = 'Cancel';

    // Shared close handler — removes overlay, removes the keydown trap,
    // restores focus to the element that was focused before the dialog opened,
    // then calls the supplied callback.
    const _close = (cb) => {
      overlay.remove();
      document.removeEventListener('keydown', _keyHandler, true);
      if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
      if (cb) cb();
    };

    // Combined keyboard handler (capture phase):
    //   Escape  — close/cancel, stopping propagation so a parent drawer's own
    //             Escape handler doesn't also fire (mirrors _editMineSkill).
    //   Tab     — wrap focus forward: after installBtn wrap to cancelBtn.
    //   Shift+Tab — wrap focus backward: before cancelBtn wrap to installBtn.
    // Trapping Tab keeps keyboard focus inside the dialog for screen-reader
    // and keyboard-only users (WCAG 2.1 SC 2.1.2 "No Keyboard Trap").
    // The only focusable controls in this modal are cancelBtn and installBtn.
    const _keyHandler = (e) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        e.preventDefault();
        _close(onCancel);
        return;
      }
      if (e.key === 'Tab') {
        if (e.shiftKey) {
          // Shift+Tab from the first control → jump to last.
          if (document.activeElement === cancelBtn) {
            e.preventDefault();
            installBtn.focus();
          }
        } else {
          // Tab from the last control → jump to first.
          if (document.activeElement === installBtn) {
            e.preventDefault();
            cancelBtn.focus();
          }
        }
      }
    };

    cancelBtn.addEventListener('click', () => _close(onCancel));

    const installBtn = document.createElement('button');
    installBtn.className = 'ap-card-btn primary';
    installBtn.textContent = collisionEntry ? 'Replace & Install Plugin' : 'Install Plugin';
    installBtn.addEventListener('click', () => _close(onConfirm));

    actions.appendChild(cancelBtn);
    actions.appendChild(installBtn);
    modal.appendChild(title);
    modal.appendChild(body);
    modal.appendChild(actions);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);

    // Register the combined keyboard handler and move focus into the dialog.
    document.addEventListener('keydown', _keyHandler, true);
    cancelBtn.focus();
  }

  async function _uninstall(skillId) {
    await new Promise((resolve) => {
      const overlay = document.createElement('div');
      overlay.className = 'mp-modal-overlay';
      const modal = document.createElement('div');
      modal.className = 'mp-modal';
      const title = document.createElement('div');
      title.className = 'mp-modal-title';
      title.textContent = 'Remove \u201C' + skillId + '\u201D?';
      const body = document.createElement('div');
      body.className = 'mp-modal-body';
      const p = document.createElement('p');
      p.textContent =
        'This will delete the skill files. You can reinstall it from the marketplace at any time.';
      body.appendChild(p);
      const actions = document.createElement('div');
      actions.className = 'mp-modal-actions';
      const cancelBtn = document.createElement('button');
      cancelBtn.className = 'mp-btn mp-btn-cancel';
      cancelBtn.textContent = 'Cancel';
      cancelBtn.addEventListener('click', () => {
        overlay.remove();
        resolve(false);
      });
      const removeBtn = document.createElement('button');
      removeBtn.className = 'mp-btn mp-btn-danger';
      removeBtn.textContent = 'Remove';
      removeBtn.addEventListener('click', () => {
        overlay.remove();
        resolve(true);
      });
      actions.appendChild(cancelBtn);
      actions.appendChild(removeBtn);
      modal.appendChild(title);
      modal.appendChild(body);
      modal.appendChild(actions);
      overlay.appendChild(modal);
      document.body.appendChild(overlay);
    }).then(async (confirmed) => {
      if (!confirmed) return;
      try {
        const resp = await fetch('/api/marketplace/uninstall/' + encodeURIComponent(skillId), {
          method: 'DELETE',
        });
        const data = await resp.json();
        if (resp.ok && data.ok) {
          // Purge commands and skills from the client-side dropdowns
          // immediately so they disappear without waiting for a page reload.
          // Look up the entry in _installed (still present before refresh())
          // to get the exact command_ids and skill_ids this plugin owned.
          // Find the plugin-bundle entry specifically (has skill_ids) — not
          // the native skill that may share the same id (e.g. "slack" exists
          // as both a native MCP skill and a claude-plugins-official bundle).
          // _installed is ordered native-first by get_installed(), so a plain
          // find() returns the native entry. We need the bundle entry.
          const entry =
            _installed.find((s) => s.id === skillId && Array.isArray(s.skill_ids)) ||
            _installed.find((s) => s.id === skillId);
          if (entry) {
            // Purge commands: try by name from install record first, then sweep
            // the live PLUGIN_COMMANDS array by plugin_id as a fallback (covers
            // records where command_ids was [] due to older server versions).
            if (typeof window.unregisterPluginCommandsByPlugin === 'function') {
              window.unregisterPluginCommandsByPlugin(skillId);
            } else if (
              Array.isArray(entry.command_ids) &&
              typeof window.unregisterPluginCommand === 'function'
            ) {
              entry.command_ids.forEach((name) => window.unregisterPluginCommand(name));
            }
            if (typeof window.unregisterUserSkill === 'function') {
              // Remove the plugin's namespaced bundled skill ids (e.g.
              // "slack__skills-block-kit") which were registered via
              // registerUserSkill during install.
              if (Array.isArray(entry.skill_ids)) {
                entry.skill_ids.forEach((id) => window.unregisterUserSkill(id));
              }
              // Also remove the parent plugin id itself in case it was
              // registered as a top-level skill entry at page load — but only
              // when this is a plugin-bundle uninstall, not a native-skill
              // removal (native skills have no skill_ids field).
              if (entry.skill_ids !== undefined) {
                window.unregisterUserSkill(skillId);
              }
            }
          }
          refresh();
        } else {
          _showAlert('Remove failed: ' + _errorMessage(data), 'error');
        }
      } catch (err) {
        _showAlert('Remove error: ' + err.message, 'error');
      }
    });
  }

  // Share opens the modal (save to OneDrive, pick people, review the email in the draft card).
  function _shareMineSkill(skillId) {
    if (window.SkillSharing && typeof window.SkillSharing.openShareModal === 'function') {
      window.SkillSharing.openShareModal(skillId, {
        postJson: _postJson,
        getJson: _getJson,
        downloadSkill: _downloadMineSkill,
        showAlert: _showAlert,
        searchPeople: _searchPeople,
        showToast: window._showConnectivityToast,
        showDraftCard: (type, data) => window._injectDraftApprovalCard(type, data),
        closeDrawer: () => window.closeDrawer && window.closeDrawer(),
        refresh,
      });
      return;
    }
    return _downloadMineSkill(skillId);
  }

  async function _getJson(url) {
    const resp = await fetch(url);
    let body = null;
    try {
      body = await resp.json();
    } catch (e) {
      body = null;
    }
    return { resp, body };
  }

  // Same source the prompt bar's @ mentions use: people in the user's own org.
  // A failed search throws, so the modal does not remember it as "no results".
  async function _searchPeople(query, signal) {
    const resp = await fetch(
      '/api/people/search?q=' + encodeURIComponent(query) + '&org_only=true',
      { signal },
    );
    if (!resp.ok) throw new Error('People search failed');
    const body = await resp.json().catch(() => ({}));
    return Array.isArray(body.people) ? body.people : [];
  }

  async function _downloadMineSkill(skillId) {
    try {
      const resp = await fetch('/api/marketplace/export/' + encodeURIComponent(skillId));
      if (!resp.ok) {
        const data = await resp.json().catch(() => ({}));
        _showAlert('Share failed: ' + _errorMessage(data), 'error');
        return;
      }
      const url = URL.createObjectURL(await resp.blob());
      const a = document.createElement('a');
      a.href = url;
      a.download = skillId + '.skill';
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      _showAlert(
        'Saved ' +
          skillId +
          '.skill. Send it to a colleague; they install it from Marketplace → Import → Choose ZIP/.skill.',
        'success',
      );
    } catch (err) {
      _showAlert('Share error: ' + err.message, 'error');
    }
  }

  async function _editMineSkill(skillId) {
    let initialMd = '';
    try {
      const resp = await fetch('/api/marketplace/skill-md/' + encodeURIComponent(skillId));
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        _showAlert('Load failed: ' + _errorMessage(data), 'error');
        return;
      }
      initialMd = data.skill_md || '';
    } catch (err) {
      _showAlert('Load error: ' + err.message, 'error');
      return;
    }

    const overlay = document.createElement('div');
    overlay.className = 'mp-modal-overlay';
    const modal = document.createElement('div');
    modal.className = 'mp-modal mp-modal-edit';

    const title = document.createElement('div');
    title.className = 'mp-modal-title';
    title.textContent = 'Edit “' + skillId + '”';

    const body = document.createElement('div');
    body.className = 'mp-modal-body';
    const hint = document.createElement('div');
    hint.style.cssText = 'font-size:.72rem;color:var(--text-sub);margin-bottom:6px;';
    hint.textContent =
      'Edit the full SKILL.md (frontmatter + body). Changes apply immediately, no restart.';
    body.appendChild(hint);
    const textarea = document.createElement('textarea');
    textarea.className = 'mp-edit-textarea';
    textarea.value = initialMd;
    textarea.spellcheck = false;
    body.appendChild(textarea);

    const actions = document.createElement('div');
    actions.className = 'mp-modal-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'mp-btn mp-btn-cancel';
    cancelBtn.textContent = 'Cancel';
    cancelBtn.addEventListener('click', () => overlay.remove());
    const saveBtn = document.createElement('button');
    saveBtn.className = 'mp-btn mp-btn-primary';
    saveBtn.textContent = 'Save';
    saveBtn.addEventListener('click', async () => {
      saveBtn.disabled = true;
      saveBtn.textContent = 'Saving...';
      try {
        const resp = await fetch('/api/marketplace/skill-md/' + encodeURIComponent(skillId), {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ skill_md: textarea.value }),
        });
        const data = await resp.json();
        if (resp.ok && data.ok) {
          overlay.remove();
          _showAlert('“' + skillId + '” updated.', 'success');
          refresh();
        } else {
          saveBtn.disabled = false;
          saveBtn.textContent = 'Save';
          _showAlert('Save failed: ' + _errorMessage(data), 'error');
        }
      } catch (err) {
        saveBtn.disabled = false;
        saveBtn.textContent = 'Save';
        _showAlert('Save error: ' + err.message, 'error');
      }
    });
    actions.appendChild(cancelBtn);
    actions.appendChild(saveBtn);

    modal.appendChild(title);
    modal.appendChild(body);
    modal.appendChild(actions);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);
    textarea.focus();

    // Escape closes only the modal — capture phase so the settings drawer's
    // document-level Escape handler doesn't also fire and close the drawer.
    const escHandler = (e) => {
      if (e.key !== 'Escape') return;
      e.stopPropagation();
      e.preventDefault();
      overlay.remove();
      document.removeEventListener('keydown', escHandler, true);
    };
    document.addEventListener('keydown', escHandler, true);
    // Also drop the handler if the modal is closed by Cancel/Save (overlay removed).
    const _origRemove = overlay.remove.bind(overlay);
    overlay.remove = () => {
      document.removeEventListener('keydown', escHandler, true);
      _origRemove();
    };
  }

  async function _submitCreate() {
    const name = (document.getElementById('mp-create-name') || {}).value || '';
    const desc = (document.getElementById('mp-create-desc') || {}).value || '';
    const instr = (document.getElementById('mp-create-instr') || {}).value || '';
    const resultEl = document.getElementById('mp-create-result');

    if (!name.trim() || !instr.trim()) {
      if (resultEl) resultEl.textContent = 'Name and Instructions are required.';
      return;
    }
    try {
      const resp = await fetch('/api/marketplace/create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name.trim(),
          description: desc.trim(),
          instructions: instr.trim(),
        }),
      });
      const data = await resp.json();
      if (resp.ok && data.ok) {
        if (resultEl) {
          const ok = document.createElement('span');
          ok.className = 'mp-success';
          ok.textContent = '\u2705 Skill "' + data.skill_id + '" created and active.';
          resultEl.textContent = '';
          resultEl.appendChild(ok);
        }
        document.getElementById('mp-create-name').value = '';
        document.getElementById('mp-create-desc').value = '';
        document.getElementById('mp-create-instr').value = '';
        // Reset upload toggle if a file was loaded
        const toggle = document.querySelector('.mp-upload-toggle');
        if (toggle) {
          toggle.textContent = '\uD83D\uDCC4 Upload .md';
          delete toggle.dataset.loaded;
          toggle.classList.remove('mp-upload-toggle-active');
        }
        const dz = document.querySelector('.mp-drop-zone');
        if (dz) dz.style.display = 'none';
        // Register skill immediately so slash commands and dock work without reload
        if (typeof window.registerUserSkill === 'function') {
          window.registerUserSkill(data.skill_id, data.display_name || data.skill_id);
        }
        setTimeout(() => {
          _switchTab('installed');
          refresh();
        }, 1500);
      } else {
        if (resultEl) resultEl.textContent = 'Error: ' + (data.detail || 'Unknown error');
      }
    } catch (err) {
      if (resultEl) resultEl.textContent = 'Error: ' + err.message;
    }
  }

  // Self-mount if the Skills settings panel is already the active one when this
  // script finishes loading — app.js's initial activateTab('skills') fires
  // before this IIFE registers MarketplacePane, so without this the panel
  // stays blank until the user re-clicks the Skills tab.
  function _selfMountIfActive() {
    const host = document.getElementById('skills-pane-mount');
    const panel = document.getElementById('spanel-skills');
    if (host && panel && !panel.classList.contains('hidden')) {
      mount(host);
    }
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', _selfMountIfActive);
  } else {
    _selfMountIfActive();
  }
})();
