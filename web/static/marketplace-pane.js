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
  let _addSubTab = 'import'; // 'import' | 'create' — active section inside the Add tab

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
    } else if (action === 'submit-create') {
      _submitCreate();
    } else if (action === 'mp-import-fetch') {
      _importFetchPreview();
    } else if (action === 'mp-import-cancel') {
      const urlInput = document.querySelector('.mp-import-url');
      if (urlInput) urlInput.value = '';
      const previewArea = document.getElementById('mp-import-preview');
      if (previewArea) {
        previewArea.classList.remove('active');
        while (previewArea.firstChild) previewArea.removeChild(previewArea.firstChild);
      }
    } else if (action === 'mp-import-install') {
      _importInstall(btn);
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
    else if (_activeTab === 'installed') _renderInstalled(content);
    else if (_activeTab === 'add') _renderAdd(content);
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
      cancelBtn.className = 'ap-card-btn';
      cancelBtn.textContent = 'Cancel';
      const approveBtn = document.createElement('button');
      approveBtn.className = 'ap-card-btn primary';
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
  async function _postWithApproval(url, payload, title, confirmLabel) {
    const first = await _postJson(url, payload);
    if (!first.resp.ok || !first.body || !first.body.consent_required) return first;
    const approved = await _confirmPermissions(title, first.body.summary, confirmLabel);
    if (!approved) return { cancelled: true };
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

  function _renderAdd(content) {
    // Sub-tabs so the user picks one path at a time (Import OR Create).
    const subTabs = document.createElement('div');
    subTabs.className = 'mp-subtabs';
    [
      ['import', 'Import from URL'],
      ['create', 'Create your own'],
    ].forEach(([id, label]) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'mp-subtab' + (_addSubTab === id ? ' mp-subtab-active' : '');
      b.textContent = label;
      b.addEventListener('click', () => {
        _addSubTab = id;
        _render();
      });
      subTabs.appendChild(b);
    });
    content.appendChild(subTabs);

    if (_addSubTab === 'import') _renderImport(content);
    else _renderCreate(content);
  }

  function _renderCreate(content) {
    const form = document.createElement('div');
    form.className = 'mp-create-form';

    const hint = document.createElement('p');
    hint.className = 'mp-create-hint';
    hint.textContent =
      'Create a custom skill by writing instructions for the AI. No code required.';
    form.appendChild(hint);

    [
      ['mp-create-name', 'Name', 'text', 'My Workflow'],
      ['mp-create-desc', 'Description', 'text', 'One line shown in the catalog'],
    ].forEach(([id, label, type, placeholder]) => {
      const lbl = document.createElement('label');
      lbl.textContent = label;
      const inp = document.createElement('input');
      inp.id = id;
      inp.type = type;
      inp.placeholder = placeholder;
      inp.className = 'mp-input';
      lbl.appendChild(inp);
      form.appendChild(lbl);
    });

    // ── Instructions: label row + toggle + drop zone + textarea ──────────
    const instrLbl = document.createElement('div');
    instrLbl.className = 'mp-instr-label-row';

    const instrLblText = document.createElement('span');
    instrLblText.textContent = 'Instructions';

    const uploadToggle = document.createElement('button');
    uploadToggle.className = 'mp-upload-toggle';
    uploadToggle.textContent = '\uD83D\uDCC4 Upload .md';
    uploadToggle.type = 'button';

    instrLbl.appendChild(instrLblText);
    instrLbl.appendChild(uploadToggle);
    form.appendChild(instrLbl);

    // Drop zone (collapsed by default)
    const dropZone = document.createElement('div');
    dropZone.className = 'mp-drop-zone';
    dropZone.style.display = 'none';
    dropZone.textContent = 'Drag & drop a .md file here, or click to browse';

    const fileInput = document.createElement('input');
    fileInput.type = 'file';
    fileInput.accept = '.md,text/markdown';
    fileInput.style.display = 'none';

    const uploadError = document.createElement('div');
    uploadError.style.cssText =
      'font-size:0.78rem;color:var(--error,#f87171);display:none;margin-top:2px;';

    form.appendChild(dropZone);
    form.appendChild(fileInput);
    form.appendChild(uploadError);

    // Textarea — always visible, upload populates it
    const instrArea = document.createElement('textarea');
    instrArea.id = 'mp-create-instr';
    instrArea.rows = 8;
    instrArea.className = 'mp-input mp-textarea';
    instrArea.placeholder = 'Describe what this skill does and how the AI should behave\u2026';
    form.appendChild(instrArea);

    // ── Toggle: open/close drop zone, or clear a loaded file ────────────
    uploadToggle.addEventListener('click', () => {
      if (uploadToggle.dataset.loaded === '1') {
        // File was loaded — clicking toggle clears it and resets
        instrArea.value = '';
        uploadToggle.textContent = '\uD83D\uDCC4 Upload .md';
        uploadToggle.classList.remove('mp-upload-toggle-active');
        delete uploadToggle.dataset.loaded;
        dropZone.style.display = 'none';
        uploadError.style.display = 'none';
      } else {
        // No file loaded — toggle the drop zone visibility
        const open = dropZone.style.display === 'none';
        dropZone.style.display = open ? '' : 'none';
        uploadToggle.classList.toggle('mp-upload-toggle-active', open);
        uploadError.style.display = 'none';
      }
    });

    // ── File reading ─────────────────────────────────────────────────────
    function _loadFile(file) {
      uploadError.style.display = 'none';
      const ext = file.name.split('.').pop().toLowerCase();
      if (ext !== 'md') {
        uploadError.textContent = 'Only .md files are supported.';
        uploadError.style.display = '';
        return;
      }
      const reader = new FileReader();
      reader.onload = (e) => {
        instrArea.value = e.target.result;
        // Collapse drop zone; update toggle to show filename with × hint
        dropZone.style.display = 'none';
        uploadToggle.classList.remove('mp-upload-toggle-active');
        uploadToggle.textContent = '\uD83D\uDCC4 ' + file.name + '  \u00D7';
        uploadToggle.dataset.loaded = '1';
      };
      reader.readAsText(file);
    }

    dropZone.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', () => {
      if (fileInput.files[0]) _loadFile(fileInput.files[0]);
      fileInput.value = '';
    });
    dropZone.addEventListener('dragover', (e) => {
      e.preventDefault();
      dropZone.classList.add('drag-over');
    });
    dropZone.addEventListener('dragleave', (e) => {
      if (!dropZone.contains(e.relatedTarget)) dropZone.classList.remove('drag-over');
    });
    dropZone.addEventListener('drop', (e) => {
      e.preventDefault();
      dropZone.classList.remove('drag-over');
      if (e.dataTransfer.files[0]) _loadFile(e.dataTransfer.files[0]);
    });

    const saveBtn = document.createElement('button');
    saveBtn.className = 'mp-create-save-btn';
    saveBtn.textContent = 'Save Skill';
    saveBtn.dataset.action = 'submit-create';
    form.appendChild(saveBtn);

    const result = document.createElement('div');
    result.id = 'mp-create-result';
    form.appendChild(result);

    content.appendChild(form);
  }

  // ── Import from URL ────────────────────────────────────────────────────────
  function _renderImport(content) {
    const wrap = document.createElement('div');
    wrap.className = 'mp-import';

    const label = document.createElement('label');
    label.textContent = 'GitHub URL \u2014 skill or plugin:';
    label.className = 'mp-import-label';

    const inputRow = document.createElement('div');
    inputRow.className = 'mp-import-row';

    const urlInput = document.createElement('input');
    urlInput.type = 'text';
    urlInput.className = 'mp-input mp-import-url';
    urlInput.placeholder = 'https://github.com/owner/repo/tree/main/my-skill-or-plugin';

    const fetchBtn = document.createElement('button');
    fetchBtn.type = 'button';
    fetchBtn.className = 'ap-card-btn primary';
    fetchBtn.textContent = 'Fetch';
    fetchBtn.dataset.action = 'mp-import-fetch';

    inputRow.appendChild(urlInput);
    inputRow.appendChild(fetchBtn);

    const errorArea = document.createElement('div');
    errorArea.id = 'mp-import-error';
    errorArea.className = 'mp-import-error';

    const previewArea = document.createElement('div');
    previewArea.id = 'mp-import-preview';
    previewArea.className = 'mp-import-preview';

    wrap.appendChild(label);
    wrap.appendChild(inputRow);
    wrap.appendChild(errorArea);
    wrap.appendChild(previewArea);

    // ── Local file install (Electron only) ──────────────────────────────
    if (window.gatorShell && typeof window.gatorShell.pickLocalSkill === 'function') {
      const divider = document.createElement('div');
      divider.className = 'mp-import-divider';
      divider.textContent = 'or install from local file';
      wrap.appendChild(divider);

      const localRow = document.createElement('div');
      localRow.className = 'mp-import-local-row';

      const zipBtn = document.createElement('button');
      zipBtn.type = 'button';
      zipBtn.className = 'ap-card-btn';
      zipBtn.textContent = '\uD83D\uDDC2\uFE0F Choose ZIP/.skill\u2026';
      zipBtn.addEventListener('click', () => _pickLocalSkill('zip', errorArea));

      const folderBtn = document.createElement('button');
      folderBtn.type = 'button';
      folderBtn.className = 'ap-card-btn';
      folderBtn.textContent = '\uD83D\uDCC2 Choose Folder\u2026';
      folderBtn.addEventListener('click', () => _pickLocalSkill('folder', errorArea));

      localRow.appendChild(zipBtn);
      localRow.appendChild(folderBtn);
      wrap.appendChild(localRow);
    }

    // ── Open a skill someone shared (works with or without Electron) ────
    const shareDivider = document.createElement('div');
    shareDivider.className = 'mp-import-divider';
    shareDivider.textContent = 'or open a skill someone shared with you';
    wrap.appendChild(shareDivider);

    const shareLabel = document.createElement('label');
    shareLabel.className = 'mp-import-label';
    shareLabel.textContent = 'Share link:';
    const shareInputId = 'mp-share-link-input';
    shareLabel.setAttribute('for', shareInputId);

    const shareRow = document.createElement('div');
    shareRow.className = 'mp-import-row';
    const shareInput = document.createElement('input');
    shareInput.type = 'text';
    shareInput.id = shareInputId;
    shareInput.className = 'mp-input mp-import-url';
    shareInput.placeholder = 'ai-gator-skill://...';
    shareInput.setAttribute('autocomplete', 'off');
    const reviewBtn = document.createElement('button');
    reviewBtn.type = 'button';
    reviewBtn.className = 'ap-card-btn primary';
    reviewBtn.textContent = 'Review';
    const reviewShared = () => _reviewSharedLink(shareInput.value, errorArea);
    reviewBtn.addEventListener('click', reviewShared);
    shareInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        reviewShared();
      }
    });
    shareInput.addEventListener('paste', (e) => {
      const pasted = e.clipboardData ? e.clipboardData.getData('text') : '';
      const sharing = window.SkillSharing;
      const link =
        sharing && typeof sharing.extractLink === 'function' ? sharing.extractLink(pasted) : '';
      if (!link) return;
      e.preventDefault();
      shareInput.value = link;
    });
    shareRow.appendChild(shareInput);
    shareRow.appendChild(reviewBtn);
    wrap.appendChild(shareLabel);
    wrap.appendChild(shareRow);

    content.appendChild(wrap);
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
