# Gator SDK (partner apps)

Lets another app — a "host", such as AMD Synapse AI — pair with a running AI Gator on the same
machine and get a docked rail: a 56px dock with app panes beside the host window, context pins,
and composer handoff.

This is a spike. The dock only turns on with `AIGATOR_PARTNER_SDK=1`, and the backend must be
spawned by the Gator shell (it needs the shell key).

## Flow

1. The host page loads `partner-sdk/js/gator-sdk.js` and calls
   `await GatorSDK.connect({ hostName: 'Your App' })`.
2. The user approves the connection in a Gator dialog. The host gets a token scoped to its origin.
3. `gator.openRail()` opens the dock beside the host window. Clicking a dock icon opens a pane:
   - **Context** — pins shared between Gator and the host.
   - **Outlook** — the user's Outlook inbox in its own `persist:outlook` session.
4. Pinning an email in the Outlook pane sends a `composer` event to the host with the subject and
   a link. The host decides how to use it.

## Client API

```js
const gator = await GatorSDK.connect({ hostName: 'Synapse' });

await gator.openRail();
await gator.closeRail();
await gator.listApps();          // [{ id: 'context', label: 'Context' }, ...]
await gator.openApp('outlook');
await gator.getContext();        // [{ id, label, url, source }]
await gator.pin(label, url);
await gator.unpin(id);

gator.on('context', ({ action, item }) => {}); // shelf added / removed
gator.on('composer', ({ item }) => {});        // a pin handed to the host's composer
```

The SDK also narrows the host page (`document.documentElement.style.width`) so the dock never
covers its content. Pass `reflow: false` to `connect()` to turn that off.

## Running it locally

1. Start the Gator shell with the flag on:

   ```
   cd shell
   $env:AIGATOR_PARTNER_SDK="1"; npx electron .
   ```

2. In the host page's console, paste the SDK source and connect:

   ```js
   const gator = await GatorSDK.connect({ hostName: 'Synapse' });
   await gator.openRail();
   ```

3. Approve the connection dialog, then click the dock icons.

The SDK discovers Gator on ports 8000 (installed app) and 8002 (dev).

## Not done in this spike

- The dock only works when Gator is installed. A browser-only mode is not built.
- Pins are read from the page's main world and are only accepted on Outlook hosts.
- Regression and integration testing has been manual in Chrome against a partner app.
