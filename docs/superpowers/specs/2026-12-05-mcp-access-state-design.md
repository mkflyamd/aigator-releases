# MCP access and launch state — design

**Date:** 2026-12-05  
**Status:** Approved for implementation planning

## Goal

Make the backend's existing MCP launch-state model the single source of truth for whether a server can start and what approval/preparation action is available. Settings and the current review flow must not make conflicting decisions. The existing Settings-based flow stays in place for this change; a future in-chat approval card can replace its presentation without changing the model.

## Current behavior and observed issue

`marketplace.mcp_service.launch_state(conn)` already returns a canonical state and reason for saved stdio connections. The Settings row consumes it. The sandbox review dialog separately fetches `/sandbox` and derives its opening copy/action from `contained` and `approved`. The Google Workspace preset wizard branches on `needs_host_consent` in the preset-spawn result instead of receiving the canonical state.

In the Electron dev instance on 8002, open-computer-use was shown as `failed` with `subprocess closed stdout / Access is denied`, while its sandbox review dialog presented the older saved contained approval. The stored record had a current sandbox approval and connect failure but no `sandbox.runtime` finding. Current source can record qualifying runtime failures, so the missing finding's provenance is not yet established. The implementation must first reproduce a fresh attempt and trace why the persisted evidence differs; it must not assume that classification or the state model itself is broken.

## Design

### 1. One state contract

Use the existing `launch` contract as the canonical contract: `{state, reason, host_consent_available}`. States remain the existing values (`blocked`, `needs_host`, `needs_review`, `needs_prepare`, `connecting`, `connected`, `failed`). Preserve the current precedence and host-consent security gate. Do not introduce a parallel `access_state`, duplicate booleans, or client-side inference from server names, `sandbox_approved`, or English error strings.

Add the `launch` result to the sandbox preview response while retaining its current declaration, access lines, problems, digests, and approved flag. The latter are review details, not alternate launch decisions. The dialog renders the same `launch` state/reason as the Settings row and only offers the action valid for that state. A host-only server continues to require the native shell consent path; the preview itself never grants consent.

For transient preset spawn attempts (notably Google Workspace), include the same `launch` object in refusal/success responses where a state is available. The wizard branches on that contract, not on its own interpretation of `needs_host_consent`. Compatibility fields may remain temporarily for existing non-UI callers, but the UI must use `launch`.

### 2. Runtime sandbox failures

Reproduce the missing `sandbox.runtime` finding on a fresh, isolated Electron dev attempt before changing failure handling. Trace the connect lifecycle from subprocess failure through `_mark_connect_failed` / `_record_runtime_finding`, including launch-field binding, connection mutation/fencing, and subsequent reads. Correct the root cause so an observed sandbox-caused failure stores a finding for the exact launch and the canonical state becomes `needs_host` with the recognized host reason. Ordinary server crashes and unrelated errors remain `failed`; stale findings remain ignored when launch fields change. Nothing may auto-start on the host: an explicit, current native consent remains mandatory.

### 3. UI consumers

- **Settings MCP row:** keep rendering the existing canonical `launch` object.
- **Sandbox review dialog:** use `launch` for state, reason, and allowed action; use the remaining preview data only for the access details the user reviews.
- **Google Workspace wizard:** use the spawn response's `launch` object to decide whether native consent is the next step, then retry using the existing flow.
- **Chat:** no in-chat approval UX is implemented in this change. The future chat card should consume the same canonical state rather than add another model.

### 4. Security and compatibility

All host approvals continue through the Electron native consent dialog and signed backend flow. No approval is inferred from a previous contained review. No route is added unless necessary; any new mutating route must use CSRF verification and shell-key protection where required. Keep current POST/PUT/PATCH/DELETE CSRF conventions. Never auto-send external messages.

## Testing and acceptance criteria

1. Unit tests prove launch-state precedence and that a fresh, qualifying sandbox-caused runtime failure yields `needs_host`; ordinary process failure remains `failed`, and stale launch evidence is ignored.
2. Route tests prove sandbox preview exposes the same launch state as the connection-list row. Preset spawn responses expose the same shape for host-consent refusal; existing security gates remain enforced.
3. JavaScript tests prove the Settings row, review dialog, and Google wizard consume `launch`, without duplicating launch decisions based on `contained`/`needs_host_consent`.
4. Run the relevant Python and JavaScript test suites.
5. Verify the end-to-end flow in the Electron dev app on port 8002: (a) contained server shows review/preparation as appropriate, (b) after a qualifying sandbox failure the row and review entry point agree on `needs_host`, (c) the native consent prompt is available only through the desktop shell, and (d) without consent the server does not start on the host. Do not test in the web UI or interact with the user's live 8006 app.
6. Confirm Google Workspace's first-run prompt derives from the same state contract and still asks for explicit native consent before starting its local process.

## Out of scope

- Replacing the Settings modal with an in-chat approval card (the agreed UX direction for later polish).
- Reworking the visual design/copy of the review modal.
- Saving additional user preferences beyond the existing sandbox declaration and approvals.
- Changing the containment classifier or granting broader sandbox/host access without evidence from the reproduction.
